import pytest
from codesense.vector_store import VectorStore
from codesense.models.core import CodeChunk, LineRange

def test_vector_store_indexing_and_search():
    store = VectorStore(tenant_id="test", path=":memory:")
    
    chunks = [
        CodeChunk(
            file_path="src/math.py",
            symbol_name="add",
            chunk_type="function",
            line_range=LineRange(start_line=1, end_line=3),
            raw_code="def add(a, b):\n    return a + b",
            docstring="Adds two numbers."
        ),
        CodeChunk(
            file_path="src/math.py",
            symbol_name="subtract",
            chunk_type="function",
            line_range=LineRange(start_line=5, end_line=7),
            raw_code="def subtract(a, b):\n    return a - b",
            docstring="Subtracts two numbers."
        )
    ]
    
    assert store.is_empty()
    store.index_chunks(chunks)
    store.index_chunks(chunks)  # re-indexing replaces chunks instead of duplicating them
    assert store.client.count(store.collection_name).count == 2

    results = store.search("addition", limit=1)
    
    assert len(results) == 1
    assert results[0].symbol_name == "add"
    
    results = store.search("minus", limit=1)
    
    assert len(results) == 1
    assert results[0].symbol_name == "subtract"
