"""
Pytest configuration for the Knowledge Base search Lambda tests

handler.py reads its configuration from the environment at import time (all
required, no fallbacks), so these must be set before the module is collected.
The credentials are dummies so that moto, not a real account, serves the calls.
"""

import os

os.environ.setdefault('KNOWLEDGE_BASE_ID', 'kb-test-123')
os.environ.setdefault('DOCUMENT_TABLE', 'DocumentMetadata-test')
os.environ.setdefault('DOCUMENT_BUCKET', 'kb-documents-test')

os.environ.setdefault('AWS_DEFAULT_REGION', 'us-east-1')
os.environ.setdefault('AWS_ACCESS_KEY_ID', 'testing')
os.environ.setdefault('AWS_SECRET_ACCESS_KEY', 'testing')
os.environ.setdefault('AWS_SECURITY_TOKEN', 'testing')
os.environ.setdefault('AWS_SESSION_TOKEN', 'testing')
