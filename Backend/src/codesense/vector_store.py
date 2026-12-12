import os
import re
import uuid
from functools import lru_cache
from pathlib import Path

from qdrant_client import QdrantClient
from qdrant_client.http import models
from sentence_transformers import SentenceTransformer
from fastembed import SparseTextEmbedding
from codesense.models.core import CodeChunk
from typing import List

DEFAULT_QDRANT_PATH = Path(__file__).resolve().parents[2] / ".qdrant_db"

_INDEX_BATCH_SIZE = 128

_shared_client: QdrantClient | None = None


def repository_tenant(user_id: str | int, repo_name: str) -> str:
    """Name the isolated index space for one repository of one user."""
    return f"{user_id}_{repo_name}"


@lru_cache(maxsize=1)
def _dense_model() -> SentenceTransformer:
    # A fast, lightweight local embedding model, loaded once per process.
    return SentenceTransformer("all-MiniLM-L6-v2")


@lru_cache(maxsize=1)
def _sparse_model() -> SparseTextEmbedding:
    return SparseTextEmbedding("Qdrant/bm25")


def _chunk_id(chunk: CodeChunk) -> str:
    # hash() is randomized per process, which left duplicates after re-indexing.
    key = f"{chunk.file_path}\0{chunk.line_range.start_line}\0{chunk.symbol_name}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))


def _create_qdrant_client(path: str | None = None) -> QdrantClient:
    if path is not None:
        return QdrantClient(path=path)

    url = os.getenv("QDRANT_URL")
    if url:
        api_key = os.getenv("QDRANT_API_KEY")
        if api_key:
            return QdrantClient(url=url, api_key=api_key)
        return QdrantClient(url=url)

    return QdrantClient(path=str(DEFAULT_QDRANT_PATH))


def _get_shared_client(path: str | None = None) -> QdrantClient:
    """Reuse a client because embedded Qdrant permits only one local process."""
    global _shared_client
    if path is not None:
        return _create_qdrant_client(path)
    if _shared_client is None:
        _shared_client = _create_qdrant_client()
    return _shared_client


def qdrant_storage_description() -> dict[str, str]:
    url = os.getenv("QDRANT_URL")
    if url:
        return {"mode": "remote"}
    return {"mode": "embedded", "path": str(DEFAULT_QDRANT_PATH)}


class VectorStore:
    def __init__(self, tenant_id: str = "default", path: str | None = None):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", tenant_id):
            raise ValueError("Invalid vector index tenant.")
        self.client = _get_shared_client(path)
        self.tenant_id = tenant_id
        self.collection_name = f"code_chunks_{tenant_id}"
        self.model = _dense_model()
        self.sparse_model = _sparse_model()

        self._ensure_collection()

    def _ensure_collection(self):
        try:
            info = self.client.get_collection(self.collection_name)
            # Check if schema has named vectors (hybrid). If not, wipe and recreate.
            vectors_config = info.config.params.vectors
            if not isinstance(vectors_config, dict) or "dense" not in vectors_config:
                print(f"[VectorStore] Migrating collection to hybrid schema...")
                self.client.delete_collection(self.collection_name)
                raise Exception("Recreate needed")
        except Exception:
            # Collection does not exist or needs migration
            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config={
                    "dense": models.VectorParams(
                        size=self.model.get_embedding_dimension(),
                        distance=models.Distance.COSINE
                    )
                },
                sparse_vectors_config={
                    "bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)
                }
            )

    def is_empty(self) -> bool:
        return self.client.count(self.collection_name, exact=False).count == 0

    @staticmethod
    def drop(tenant_id: str) -> None:
        """Remove a repository's collection without loading the embedding models."""
        _get_shared_client().delete_collection(f"code_chunks_{tenant_id}")

    def clear_collection(self):
        """Delete and recreate the collection to wipe all old data."""
        try:
            self.client.delete_collection(self.collection_name)
        except Exception:
            pass
        self._ensure_collection()

    def delete_file_chunks(self, file_path: str):
        """Delete all chunks belonging to a specific file for incremental updates."""
        try:
            self.client.delete(
                collection_name=self.collection_name,
                points_selector=models.FilterSelector(
                    filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key="file_path",
                                match=models.MatchValue(value=file_path)
                            )
                        ]
                    )
                )
            )
        except Exception as e:
            print(f"Error deleting chunks for {file_path}: {e}")
            
    def index_chunks(self, chunks: List[CodeChunk]):
        for start in range(0, len(chunks), _INDEX_BATCH_SIZE):
            self._index_batch(chunks[start:start + _INDEX_BATCH_SIZE])

    def _index_batch(self, chunks: List[CodeChunk]):
        texts = []
        payloads = []
        ids = []
        
        for chunk in chunks:
            text = f"{chunk.chunk_type} {chunk.symbol_name}\n"
            if chunk.docstring:
                text += f"Docstring: {chunk.docstring}\n"
            text += f"Code: {chunk.raw_code}"
            
            texts.append(text)
            payloads.append(chunk.model_dump())
            ids.append(_chunk_id(chunk))
            
        embeddings = self.model.encode(texts)
        sparse_embeddings = list(self.sparse_model.embed(texts))
        
        vectors = {
            "dense": embeddings.tolist(),
            "bm25": [
                models.SparseVector(
                    indices=sparse.indices.tolist(),
                    values=sparse.values.tolist()
                ) for sparse in sparse_embeddings
            ]
        }
        
        self.client.upsert(
            collection_name=self.collection_name,
            points=models.Batch(
                ids=ids,
                vectors=vectors,
                payloads=payloads
            )
        )
        
    def search(self, query: str, limit: int = 5) -> List[CodeChunk]:
        query_dense = self.model.encode(query).tolist()
        query_sparse = next(self.sparse_model.embed([query]))
        
        results = self.client.query_points(
            collection_name=self.collection_name,
            prefetch=[
                models.Prefetch(
                    query=query_dense,
                    using="dense",
                    limit=limit,
                ),
                models.Prefetch(
                    query=models.SparseVector(
                        indices=query_sparse.indices.tolist(),
                        values=query_sparse.values.tolist(),
                    ),
                    using="bm25",
                    limit=limit,
                ),
            ],
            query=models.FusionQuery(fusion=models.Fusion.RRF),
            limit=limit
        ).points
        
        return [CodeChunk(**(hit.payload or {})) for hit in results]
