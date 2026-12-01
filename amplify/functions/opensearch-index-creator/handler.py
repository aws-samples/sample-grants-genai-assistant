"""
CloudFormation Custom Resource Lambda
Creates OpenSearch index for Bedrock Knowledge Base
"""
import json
import os
import boto3
import requests
from requests_aws4auth import AWS4Auth
import cfnresponse

def handler(event, context):
    """Handle CloudFormation custom resource requests"""
    
    print(f"Event: {json.dumps(event)}")
    
    request_type = event['RequestType']
    properties = event['ResourceProperties']
    
    # Generate stable physical resource ID
    index_name = properties.get('IndexName', 'bedrock-knowledge-base-default-index')
    collection_endpoint = properties.get('CollectionEndpoint', 'unknown')
    physical_id = f"{collection_endpoint}/{index_name}"
    
    try:
        if request_type == 'Create':
            create_index(properties)
            cfnresponse.send(event, context, cfnresponse.SUCCESS, {
                'Message': 'Index created successfully',
                'IndexName': index_name
            }, physicalResourceId=physical_id)
        
        elif request_type == 'Update':
            # Index already exists, nothing to do
            cfnresponse.send(event, context, cfnresponse.SUCCESS, {
                'Message': 'Index already exists',
                'IndexName': index_name
            }, physicalResourceId=physical_id)
        
        elif request_type == 'Delete':
            # Don't delete the index on stack deletion
            # Knowledge Base data should persist
            cfnresponse.send(event, context, cfnresponse.SUCCESS, {
                'Message': 'Index preserved (not deleted)',
                'IndexName': index_name
            }, physicalResourceId=physical_id)
    
    except Exception as e:
        print(f"Error: {str(e)}")
        cfnresponse.send(event, context, cfnresponse.FAILED, {
            'Message': str(e)
        })

def create_index(properties):
    """Create the OpenSearch index"""
    
    collection_endpoint = properties['CollectionEndpoint']
    index_name = properties['IndexName']
    # Use region from properties, environment, or Lambda's AWS_REGION
    region = properties.get('Region') or os.environ.get('AWS_REGION', 'us-east-2')
    
    print(f"Creating index '{index_name}' at endpoint '{collection_endpoint}'")
    
    # Get AWS credentials
    session = boto3.Session()
    credentials = session.get_credentials()
    
    # Create AWS4Auth
    awsauth = AWS4Auth(
        credentials.access_key,
        credentials.secret_key,
        region,
        'aoss',
        session_token=credentials.token
    )
    
    # Index configuration for Bedrock Knowledge Base
    index_body = {
        "settings": {
            "index": {
                "knn": True,
                "knn.algo_param.ef_search": 512
            }
        },
        "mappings": {
            "properties": {
                "bedrock-knowledge-base-default-vector": {
                    "type": "knn_vector",
                    "dimension": 1024,
                    "method": {
                        "name": "hnsw",
                        # NOTE: NextGen OpenSearch Serverless does NOT support the
                        # 'engine' parameter in the k-NN mapping (rejects with
                        # "Field parameter 'engine' is not supported"). The engine is
                        # managed by the service. Classic aoss required engine: faiss;
                        # NextGen must omit it. name/parameters/space_type are accepted.
                        "parameters": {
                            "ef_construction": 512,
                            "m": 16
                        },
                        "space_type": "l2"
                    }
                },
                "AMAZON_BEDROCK_TEXT_CHUNK": {
                    "type": "text"
                },
                "AMAZON_BEDROCK_METADATA": {
                    "type": "text",
                    "index": False
                }
            }
        }
    }
    
    # Single source of truth for the vector field and its dimension: read them back
    # out of the mapping we are about to create, so the search probe below cannot
    # drift from the index.
    vector_field = 'bedrock-knowledge-base-default-vector'
    vector_dimension = index_body['mappings']['properties'][vector_field]['dimension']
    
    # Create index
    url = f"{collection_endpoint}/{index_name}"
    
    print(f"Sending PUT request to: {url}")
    response = requests.put(
        url,
        auth=awsauth,
        json=index_body,
        headers={'Content-Type': 'application/json'},
        timeout=30
    )
    
    print(f"Response status: {response.status_code}")
    print(f"Response body: {response.text}")
    
    if response.status_code in [200, 201]:
        print("✅ Index created successfully")
    elif response.status_code == 400 and 'resource_already_exists' in response.text:
        print("✅ Index already exists")
    else:
        raise Exception(f"Failed to create index: {response.status_code} - {response.text}")
    
    # CRITICAL: Verify index is actually queryable before returning
    # This prevents race condition where KB tries to use index before it's ready
    print("🔍 Verifying index is queryable...")
    import time
    
    # EU regions may need more time for OpenSearch propagation
    max_retries = 40  # 2 minutes total (40 * 3 seconds)
    initial_wait = 10  # Wait 10 seconds before first check (for EU regions)
    
    print(f"⏳ Initial wait of {initial_wait} seconds for OpenSearch propagation...")
    # nosemgrep: arbitrary-sleep - Intentional: OpenSearch index needs time to propagate, especially in EU regions
    time.sleep(initial_wait)
    
    index_ready = False
    
    for attempt in range(max_retries):
        try:
            # First verify index exists
            verify_response = requests.get(
                url,
                auth=awsauth,
                headers={'Content-Type': 'application/json'},
                timeout=15  # Increased timeout for EU regions
            )
            
            if verify_response.status_code == 200:
                print(f"✅ Index exists (attempt {attempt + 1})")
                
                # Now verify index is actually ready for queries by checking mappings
                mappings_url = f"{url}/_mapping"
                mappings_response = requests.get(
                    mappings_url,
                    auth=awsauth,
                    headers={'Content-Type': 'application/json'},
                    timeout=15
                )
                
                if mappings_response.status_code == 200:
                    mappings_data = mappings_response.json()
                    # Verify the vector field exists in mappings
                    if index_name in mappings_data:
                        properties = mappings_data[index_name].get('mappings', {}).get('properties', {})
                        if 'bedrock-knowledge-base-default-vector' in properties:
                            print(f"✅ Index fully ready with vector mappings (attempt {attempt + 1})")
                            index_ready = True
                            break
                        else:
                            print(f"⏳ Index exists but vector field not in mappings yet (attempt {attempt + 1}/{max_retries})")
                    else:
                        print(f"⏳ Index exists but mappings not ready (attempt {attempt + 1}/{max_retries})")
                else:
                    print(f"⏳ Index exists but mappings not queryable: {mappings_response.status_code} (attempt {attempt + 1}/{max_retries})")
            else:
                print(f"⏳ Index not ready yet: {verify_response.status_code} (attempt {attempt + 1}/{max_retries})")
        except requests.exceptions.Timeout:
            print(f"⏳ Request timeout on attempt {attempt + 1}/{max_retries} - retrying...")
        except Exception as e:
            print(f"⏳ Verification attempt {attempt + 1} failed: {e}")
        
        if attempt < max_retries - 1:
            # nosemgrep: arbitrary-sleep - Intentional: Retry interval for OpenSearch index verification polling
            time.sleep(3)  # Wait 3 seconds between retries
    
    if not index_ready:
        raise Exception(f"Index created but not fully ready after {max_retries * 3 + initial_wait} seconds")
    
    # Extra wait to ensure OpenSearch has fully committed the index
    print("⏳ Final 15-second wait to ensure full propagation...")
    # nosemgrep: arbitrary-sleep - Intentional: Final wait to ensure OpenSearch index is fully committed
    time.sleep(15)
    
    # CRITICAL: everything above only exercises the indexing and control paths.
    # Wake and verify the SEARCH path too, before the custom resource reports
    # success. Deliberately outside the verification loop above, whose broad
    # exception handler would otherwise swallow a warm-up failure and retry it.
    warm_search_path(url, awsauth, vector_field, vector_dimension)
    
    print("✅ Index verification complete!")
    return True

def warm_search_path(url, awsauth, vector_field, vector_dimension,
                     max_wait_seconds=300, interval_seconds=5):
    """Wake and verify the collection's SEARCH component against the index.
    
    NextGen OpenSearch Serverless wakes its search and indexing workers
    independently, and each stays at 0 OCU until it receives its own traffic;
    the first request to a component waits 10-30 seconds while capacity is
    restored. Index creation and mapping verification above only touch the
    indexing/control path, so the search workers are still cold when Bedrock
    validates the knowledge base storage configuration a few seconds later.
    Bedrock gives up inside that window and returns a bare
    "The knowledge base storage configuration provided is invalid".
    
    Paying the search wake-up here moves it onto this Lambda's 15-minute clock
    and proves the search path answers before CloudFormation proceeds.
    """
    
    import time
    
    count_url = f"{url}/_count"
    search_url = f"{url}/_search"
    
    # k-NN probe against the field this handler just mapped. Zero vector of the
    # mapped dimension: the result is irrelevant, a 200 is the signal.
    probe_body = {
        "size": 1,
        "query": {
            "knn": {
                vector_field: {
                    "vector": [0.0] * vector_dimension,
                    "k": 1
                }
            }
        }
    }
    
    print(f"🔥 Warming search path (budget {max_wait_seconds}s, probe dimension {vector_dimension})...")
    
    started = time.time()
    attempt = 0
    last_status = 'no response'
    
    while True:
        attempt += 1
        
        for label, method, probe_url, kwargs in (
            ('_count', requests.get, count_url, {}),
            ('_search', requests.post, search_url, {'json': probe_body})
        ):
            request_started = time.time()
            try:
                response = method(
                    probe_url,
                    auth=awsauth,
                    headers={'Content-Type': 'application/json'},
                    timeout=60,
                    **kwargs
                )
                request_elapsed = time.time() - request_started
                last_status = f"{label} {response.status_code}"
                print(f"🔎 {label} attempt {attempt}: status {response.status_code} in {request_elapsed:.1f}s")
                if response.status_code == 200:
                    print(f"🔎 {label} body: {response.text}")
                    print(f"✅ Search path live via {label} after {time.time() - started:.1f}s "
                          f"total ({attempt} attempt(s))")
                    return True
                print(f"🔎 {label} body: {response.text}")
            except requests.exceptions.Timeout:
                request_elapsed = time.time() - request_started
                last_status = f"{label} timeout"
                print(f"⏳ {label} attempt {attempt}: timeout after {request_elapsed:.1f}s")
            except Exception as e:
                request_elapsed = time.time() - request_started
                last_status = f"{label} error: {e}"
                print(f"⏳ {label} attempt {attempt}: failed after {request_elapsed:.1f}s - {e}")
        
        elapsed = time.time() - started
        if elapsed + interval_seconds >= max_wait_seconds:
            raise Exception(
                f"Search path warm-up failed: no HTTP 200 from {count_url} or {search_url} "
                f"after {attempt} attempt(s) over {elapsed:.1f}s (budget {max_wait_seconds}s); "
                f"last response was {last_status}. The collection's search component never "
                f"became queryable, so the Bedrock knowledge base would be validated against a "
                f"cold search path. Failing the custom resource rather than reporting success."
            )
        
        print(f"⏳ Search path not live yet after {elapsed:.1f}s - retrying in {interval_seconds}s")
        # nosemgrep: arbitrary-sleep - Intentional: Retry interval while NextGen search capacity wakes from 0 OCU
        time.sleep(interval_seconds)
