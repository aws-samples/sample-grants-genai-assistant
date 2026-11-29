"""
Cross-user isolation tests for the Knowledge Base search Lambda

Covers the two controls added for the kb-search cross-user leak:

- AI-1: enrich_search_results() fails closed - a result is returned only when the
  per-caller DynamoDB lookup positively establishes the caller's ownership.
- AI-2: the Bedrock Retrieve request is scoped to
  s3://<DOCUMENT_BUCKET>/user-<caller sub>/ via a startsWith filter on the
  built-in 'x-amz-bedrock-kb-source-uri' key.

DynamoDB is served by moto, Bedrock Agent Runtime by a local stand-in that
applies the same filter semantics Bedrock does. No AWS account is touched.
"""

import os
import sys

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

# Add handler to path
sys.path.insert(0, os.path.dirname(__file__))
import handler

OWNER_SUB = '11111111-1111-1111-1111-111111111111'
OTHER_SUB = '22222222-2222-2222-2222-222222222222'

OWNER_DOC_ID = 'doc-owner-aaa'
OTHER_DOC_ID = 'doc-other-bbb'

OWNER_CHUNK_TEXT = 'Owner budget narrative for the NSF CAREER award.'
OTHER_CHUNK_TEXT = 'CONFIDENTIAL salary table belonging to the other user.'

QUERY = 'budget narrative salary'


def _chunk(sub, doc_id, filename, text):
    """A retrievalResults entry shaped like Bedrock's Retrieve response"""
    return {
        'content': {'text': text},
        'location': {
            's3Location': {
                'uri': f"s3://{handler.DOCUMENT_BUCKET}/user-{sub}/{doc_id}/{filename}"
            }
        },
        'metadata': {
            'x-amz-bedrock-kb-source-uri':
                f"s3://{handler.DOCUMENT_BUCKET}/user-{sub}/{doc_id}/{filename}",
            'category': 'reference'
        },
        'score': 0.9
    }


CORPUS = [
    _chunk(OWNER_SUB, OWNER_DOC_ID, 'own-budget.pdf', OWNER_CHUNK_TEXT),
    _chunk(OTHER_SUB, OTHER_DOC_ID, 'secret-salaries.pdf', OTHER_CHUNK_TEXT),
]


class FakeBedrockAgentRuntime:
    """
    Local stand-in for bedrock-agent-runtime that records every Retrieve request
    and applies the startsWith source-URI filter the way Bedrock does.
    """

    def __init__(self, corpus):
        self.corpus = corpus
        self.calls = []

    def retrieve(self, **kwargs):
        self.calls.append(kwargs)
        vector_config = kwargs['retrievalConfiguration']['vectorSearchConfiguration']
        metadata_filter = vector_config.get('filter')

        matches = [c for c in self.corpus if _filter_matches(metadata_filter, c)]
        return {'retrievalResults': matches[:vector_config['numberOfResults']]}


def _filter_matches(metadata_filter, chunk):
    """Evaluate the subset of Bedrock filter syntax this test needs"""
    if metadata_filter is None:
        return True

    if 'startsWith' in metadata_filter:
        condition = metadata_filter['startsWith']
        value = chunk['metadata'].get(condition['key'], '')
        return value.startswith(condition['value'])

    if 'equals' in metadata_filter:
        condition = metadata_filter['equals']
        return chunk['metadata'].get(condition['key']) == condition['value']

    if 'andAll' in metadata_filter:
        return all(_filter_matches(c, chunk) for c in metadata_filter['andAll'])

    if 'orAll' in metadata_filter:
        return any(_filter_matches(c, chunk) for c in metadata_filter['orAll'])

    raise AssertionError(f"Unsupported filter in test stand-in: {metadata_filter}")


def _appsync_event(sub, email='owner@example.com', query=QUERY):
    """AppSync Lambda-resolver event with Cognito claims on identity"""
    return {
        'typeName': 'Query',
        'fieldName': 'searchKnowledgeBase',
        'identity': {
            'sub': sub,
            'issuer': 'https://cognito-idp.us-east-1.amazonaws.com/us-east-1_test',
            'username': email,
            'claims': {
                'sub': sub,
                'email': email,
                'token_use': 'id',
                'cognito:username': email
            },
            'sourceIp': ['203.0.113.10'],
            'defaultAuthStrategy': 'ALLOW'
        },
        'arguments': {
            'query': query,
            'filters': None,
            'limit': 10,
            'offset': 0
        },
        'request': {'headers': {}},
        'source': None
    }


def _document_item(sub, doc_id, filename):
    return {
        'userId': sub,
        'documentId': doc_id,
        'filename': filename,
        'contentType': 'application/pdf',
        'fileSize': 2048,
        'uploadDate': '2024-01-15T10:30:00Z',
        'category': 'reference',
        'agency': 'NSF',
        's3Key': f"user-{sub}/{doc_id}/{filename}",
        's3Bucket': handler.DOCUMENT_BUCKET,
        'status': 'ready',
        'vectorIndexed': True
    }


@pytest.fixture
def document_table():
    """DocumentMetadata table in moto, keyed exactly as amplify/data/resource.ts"""
    with mock_aws():
        dynamodb = boto3.resource('dynamodb', region_name='us-east-1')
        table = dynamodb.create_table(
            TableName=handler.DOCUMENT_TABLE,
            KeySchema=[
                {'AttributeName': 'userId', 'KeyType': 'HASH'},
                {'AttributeName': 'documentId', 'KeyType': 'RANGE'}
            ],
            AttributeDefinitions=[
                {'AttributeName': 'userId', 'AttributeType': 'S'},
                {'AttributeName': 'documentId', 'AttributeType': 'S'}
            ],
            BillingMode='PAY_PER_REQUEST'
        )
        table.put_item(Item=_document_item(OWNER_SUB, OWNER_DOC_ID, 'own-budget.pdf'))
        table.put_item(Item=_document_item(OTHER_SUB, OTHER_DOC_ID, 'secret-salaries.pdf'))

        original = handler.dynamodb
        handler.dynamodb = dynamodb
        try:
            yield table
        finally:
            handler.dynamodb = original


@pytest.fixture
def fake_bedrock():
    original = handler.bedrock_agent_runtime
    stub = FakeBedrockAgentRuntime(CORPUS)
    handler.bedrock_agent_runtime = stub
    try:
        yield stub
    finally:
        handler.bedrock_agent_runtime = original


def _excerpts(response):
    return ' '.join(r.get('excerpt', '') for r in response['results'])


# ---------------------------------------------------------------------------
# The leak, before and after
# ---------------------------------------------------------------------------

def legacy_enrich_search_results(results, user_id, table):
    """
    The pre-fix enrich_search_results() body, kept as a regression witness.

    Two paths failed open: a lookup miss labelled the result 'Unknown' and
    appended it anyway, and a DynamoDB ClientError did the same. The chunk body
    and metadata were returned either way.
    """
    enriched = []
    for result in results:
        document_id = result.get('documentId')
        if not document_id or document_id == 'unknown':
            continue
        try:
            response = table.get_item(
                Key={'userId': user_id, 'documentId': document_id}
            )
            item = response.get('Item')
            if item:
                result['filename'] = item.get('filename', 'Unknown')
            else:
                result['filename'] = 'Unknown'
            enriched.append(result)
        except ClientError:
            result['filename'] = 'Unknown'
            enriched.append(result)
    return enriched


def test_pre_fix_code_path_leaked_the_other_users_chunk(document_table, fake_bedrock):
    """
    Witness for the vulnerability: unscoped retrieval plus the old enrichment
    returned the other user's chunk body to the owner for this same query.
    """
    unscoped = handler.perform_semantic_search(
        query=QUERY, metadata_filter=None, limit=20
    )
    assert any(r['documentId'] == OTHER_DOC_ID for r in unscoped), \
        'unscoped retrieval should see both users (that was the bug)'

    leaked = legacy_enrich_search_results(unscoped, OWNER_SUB, document_table)

    other = [r for r in leaked if r['documentId'] == OTHER_DOC_ID]
    assert len(other) == 1, 'pre-fix enrichment returned the non-owned result'
    assert OTHER_CHUNK_TEXT in other[0]['excerpt'], \
        'pre-fix response carried the other user chunk body'
    assert other[0]['filename'] == 'Unknown', \
        "pre-fix masking only sanitized the filename"


def test_other_users_chunk_is_absent_after_the_fix(document_table, fake_bedrock):
    """Same query, same corpus, through the real handler: no foreign content."""
    response = handler.lambda_handler(_appsync_event(OWNER_SUB), None)

    returned_ids = [r['documentId'] for r in response['results']]
    assert OTHER_DOC_ID not in returned_ids
    assert OTHER_CHUNK_TEXT not in _excerpts(response)
    assert f"user-{OTHER_SUB}" not in str(response)
    assert 'Unknown' not in [r.get('filename') for r in response['results']]


def test_owner_still_finds_their_own_document(document_table, fake_bedrock):
    """The fix must not be a blanket deny - the owner's own chunk comes back."""
    response = handler.lambda_handler(_appsync_event(OWNER_SUB), None)

    assert response['total'] == 1
    assert len(response['results']) == 1

    result = response['results'][0]
    assert result['documentId'] == OWNER_DOC_ID
    assert result['filename'] == 'own-budget.pdf'
    assert OWNER_CHUNK_TEXT in result['excerpt']
    assert result['metadata']['agency'] == 'NSF'


def test_each_user_sees_only_their_own_document(document_table, fake_bedrock):
    """Run the same query as the other user: they get their own chunk, not the owner's."""
    response = handler.lambda_handler(
        _appsync_event(OTHER_SUB, email='other@example.com'), None
    )

    assert [r['documentId'] for r in response['results']] == [OTHER_DOC_ID]
    assert OWNER_CHUNK_TEXT not in _excerpts(response)


# ---------------------------------------------------------------------------
# AI-2: the Retrieve request itself
# ---------------------------------------------------------------------------

def test_retrieve_request_carries_the_caller_prefix_filter(document_table, fake_bedrock):
    """
    The primary control: the request sent to Bedrock must restrict retrieval to
    the caller's own prefix, so foreign chunks are never retrieved at all.
    """
    handler.lambda_handler(_appsync_event(OWNER_SUB), None)

    assert len(fake_bedrock.calls) == 1
    request = fake_bedrock.calls[0]
    assert request['knowledgeBaseId'] == handler.KNOWLEDGE_BASE_ID

    vector_config = request['retrievalConfiguration']['vectorSearchConfiguration']
    assert vector_config['filter'] == {
        'startsWith': {
            'key': 'x-amz-bedrock-kb-source-uri',
            'value': f"s3://{handler.DOCUMENT_BUCKET}/user-{OWNER_SUB}/"
        }
    }


def test_caller_filter_requires_identity_and_bucket():
    """The filter builder refuses to produce an unscoped search."""
    with pytest.raises(Exception, match='caller identity is required'):
        handler.build_caller_source_uri_filter(None)

    original = handler.DOCUMENT_BUCKET
    handler.DOCUMENT_BUCKET = ''
    try:
        with pytest.raises(Exception, match='DOCUMENT_BUCKET is not configured'):
            handler.build_caller_source_uri_filter(OWNER_SUB)
    finally:
        handler.DOCUMENT_BUCKET = original


def test_anonymous_caller_is_rejected(document_table, fake_bedrock):
    """No Cognito claims means no scoping is possible, so the search is refused."""
    event = _appsync_event(OWNER_SUB)
    event['identity'] = None

    with pytest.raises(Exception, match='Unauthorized'):
        handler.lambda_handler(event, None)

    assert fake_bedrock.calls == [], 'retrieval must not run for an unidentified caller'


# ---------------------------------------------------------------------------
# AI-1: enrichment fails closed
# ---------------------------------------------------------------------------

def test_lookup_miss_drops_the_result(document_table, fake_bedrock):
    """A document absent from the caller's partition is dropped, not labelled."""
    foreign = handler.perform_semantic_search(
        query=QUERY,
        metadata_filter=handler.build_caller_source_uri_filter(OTHER_SUB),
        limit=20
    )

    assert handler.enrich_search_results(foreign, OWNER_SUB) == []


def test_dynamodb_error_drops_the_result(document_table, fake_bedrock, monkeypatch):
    """A DynamoDB failure leaves ownership unverified, so nothing is returned."""
    own = handler.perform_semantic_search(
        query=QUERY,
        metadata_filter=handler.build_caller_source_uri_filter(OWNER_SUB),
        limit=20
    )
    assert len(own) == 1

    def exploding_get_item(**_kwargs):
        raise ClientError(
            {'Error': {'Code': 'ProvisionedThroughputExceededException',
                       'Message': 'throttled'}},
            'GetItem'
        )

    monkeypatch.setattr(document_table, 'get_item', exploding_get_item)
    monkeypatch.setattr(handler.dynamodb, 'Table', lambda _name: document_table)

    assert handler.enrich_search_results(own, OWNER_SUB) == []


def test_enrichment_failure_does_not_fall_back_to_unfiltered_results(
    document_table, fake_bedrock, monkeypatch
):
    """
    The removed fallback: lambda_handler must not substitute the unasserted
    search results when enrichment raises.
    """
    def exploding_enrich(_results, _user_id):
        raise RuntimeError('enrichment exploded')

    monkeypatch.setattr(handler, 'enrich_search_results', exploding_enrich)

    with pytest.raises(RuntimeError, match='enrichment exploded'):
        handler.lambda_handler(_appsync_event(OWNER_SUB), None)


def test_ownership_invariant_rejects_mismatched_record():
    """is_owned_by_caller() asserts the record's userId, not just lookup success."""
    assert handler.is_owned_by_caller(_document_item(OWNER_SUB, OWNER_DOC_ID, 'a.pdf'), OWNER_SUB)
    assert not handler.is_owned_by_caller(_document_item(OTHER_SUB, OTHER_DOC_ID, 'b.pdf'), OWNER_SUB)
    assert not handler.is_owned_by_caller(None, OWNER_SUB)
    assert not handler.is_owned_by_caller(_document_item(OWNER_SUB, OWNER_DOC_ID, 'a.pdf'), None)
