import sys
import argparse
from pathlib import Path
from codesense.ingestion.parser import CodeParser
from codesense.ingestion.chunker import SemanticChunker
from codesense.ingestion.symbol_table import SymbolExtractor
from codesense.vector_store import VectorStore
from codesense.graph_store import GraphStore
from codesense.agents.semantic_search import SemanticSearchAgent
from codesense.agents.dependency_graph import DependencyGraphAgent

SKIP_DIRS = {".venv", "__pycache__", "tests", ".git", ".qdrant_db", "node_modules", "dist", "build", "target"}
SUPPORTED_EXTENSIONS = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java"}
MAX_SOURCE_FILE_BYTES = 1_000_000

def _is_indexable(file_path: Path) -> bool:
    """Skip links, which could expose files outside the repository, and huge files."""
    return (
        not file_path.is_symlink()
        and file_path.is_file()
        and file_path.stat().st_size <= MAX_SOURCE_FILE_BYTES
    )

def _iter_source_files(path: Path):
    root = path.resolve()
    for file_path in root.rglob("*"):
        if (
            file_path.suffix.lower() in SUPPORTED_EXTENSIONS
            and not any(part in SKIP_DIRS for part in file_path.relative_to(root).parts)
            and file_path.resolve().is_relative_to(root)
            and _is_indexable(file_path)
        ):
            yield file_path

def index_repo(repo_path: str, vector_store=None):
    path = Path(repo_path)
    if not path.exists() or not path.is_dir():
        # Raise instead of exiting: this also runs inside the Celery worker.
        raise ValueError(f"{repo_path} is not a valid directory.")
        
    parser = CodeParser()
    chunker = SemanticChunker()
    if vector_store is None:
        vector_store = VectorStore()
    
    print(f"--- Indexing repository {repo_path} ---")
    all_chunks = []
    for file_path in _iter_source_files(path):
        try:
            tree, code = parser.parse_file(str(file_path))
            chunks = chunker.chunk_node(tree.root_node, code, str(file_path))
            all_chunks.extend(chunks)
            print(f"Parsed {file_path.name}: {len(chunks)} chunks")
        except Exception as e:
            print(f"Error parsing {file_path}: {e}")
            
    print(f"\nExtracted a total of {len(all_chunks)} chunks. Embedding and indexing...")
    vector_store.clear_collection()
    vector_store.index_chunks(all_chunks)
    # DO NOT close vector_store.client since it's a shared singleton
    print("Vector indexing complete.")

def graph_index_repo(repo_path: str, graph_store=None):
    path = Path(repo_path)
    if not path.exists() or not path.is_dir():
        # Raise instead of exiting: this also runs inside the Celery worker.
        raise ValueError(f"{repo_path} is not a valid directory.")
        
    parser = CodeParser()
    chunker = SemanticChunker()
    extractor = SymbolExtractor()
    if graph_store is None:
        graph_store = GraphStore()
    
    print(f"--- Graph-indexing repository {repo_path} ---")
    print("Clearing existing graph...")
    graph_store.clear_graph()
    
    all_chunks = []
    all_refs = []
    for file_path in _iter_source_files(path):
        try:
            tree, code = parser.parse_file(str(file_path))
            chunks = chunker.chunk_node(tree.root_node, code, str(file_path))
            refs = extractor.extract_references(tree.root_node, code, str(file_path))
            all_chunks.extend(chunks)
            all_refs.extend(refs)
            print(f"Parsed {file_path.name}: {len(chunks)} symbols, {len(refs)} references")
        except Exception as e:
            print(f"Error parsing {file_path}: {e}")
    
    print(f"\nInserting {len(all_chunks)} nodes into Neo4j...")
    graph_store.index_chunks(all_chunks)
    print(f"Inserting {len(all_refs)} edges into Neo4j...")
    graph_store.index_references(all_refs)
    print("Graph indexing complete.")


def refresh_indexes(repo_path: str, vector_store=None, graph_store=None):
    """Rebuild both indexes from the repository's current working tree."""
    index_repo(repo_path, vector_store=vector_store)
    graph_index_repo(repo_path, graph_store=graph_store)


def incremental_refresh_indexes(repo_path: str, vector_store=None, graph_store=None, changed_files: list[str] = None) -> str:
    """Only re-index files that were changed by the last refactor or a git pull.
    Returns a status message.
    """
    import subprocess
    path = Path(repo_path).resolve()

    if changed_files is None:
        result = subprocess.run(
            ["git", "--no-pager", "diff", "--name-only"],
            cwd=str(path),
            capture_output=True,
            text=True,
            check=False,
        )
        changed_files = [f.strip() for f in result.stdout.strip().splitlines()]
        
    changed_files = [f for f in changed_files if any(f.endswith(ext) for ext in SUPPORTED_EXTENSIONS)]

    if not changed_files:
        return "No changed source files detected. Indexes are up to date."

    parser_ = CodeParser()
    chunker = SemanticChunker()
    extractor = SymbolExtractor()
    
    if vector_store is None:
        vector_store = VectorStore()
    if graph_store is None:
        graph_store = GraphStore()

    total_chunks = 0
    total_refs = 0

    for rel_file in changed_files:
        file_path = path / rel_file
        abs_path = str(file_path)

        # Delete old data for this file from both stores
        vector_store.delete_file_chunks(abs_path)
        graph_store.delete_file_nodes(abs_path)

        if any(part in SKIP_DIRS for part in Path(rel_file).parts):
            continue
        if not file_path.resolve().is_relative_to(path) or not _is_indexable(file_path):
            # Deleted by the refactor, or not safe to index
            print(f"  Removed index entries for: {rel_file}")
            continue

        try:
            tree, code = parser_.parse_file(abs_path)
            chunks = chunker.chunk_node(tree.root_node, code, abs_path)
            refs = extractor.extract_references(tree.root_node, code, abs_path)
            vector_store.index_chunks(chunks)
            graph_store.index_chunks(chunks)
            graph_store.index_references(refs)
            total_chunks += len(chunks)
            total_refs += len(refs)
            print(f"  Re-indexed {rel_file}: {len(chunks)} chunks, {len(refs)} refs")
        except Exception as e:
            print(f"  Error re-indexing {rel_file}: {e}")

    return (
        f"Incrementally re-indexed {len(changed_files)} file(s): "
        f"{total_chunks} chunks, {total_refs} references updated."
    )

def search_repo(query: str):
    agent = SemanticSearchAgent()
    print(f"--- Searching codebase for: '{query}' ---")
    
    results = agent.search_codebase(query)
    
    if not results:
        print("No results found.")
        return
        
    for res in results:
        print(f"\n[{res['rank']}] {res['chunk_type'].upper()} {res['symbol_name']} in {res['file_path']} (Lines {res['line_range']})")
        lines = res['snippet'].splitlines()
        preview = "\n    ".join(lines[:5])
        if len(lines) > 5:
            preview += "\n    ..."
        print(f"    {preview}")

def impact_analysis(symbol_name: str, max_hops: int):
    agent = DependencyGraphAgent()
    print(f"--- Impact analysis for symbol: '{symbol_name}' (max {max_hops} hops) ---")
    
    result = agent.get_impact(symbol_name, max_hops=max_hops)
    print(f"\n{result['summary']}")

def query_supervisor(question: str):
    from codesense.agents.supervisor import SupervisorAgent
    agent = SupervisorAgent()
    print(f"\n--- CodeSense: Answering '{question}' ---")
    answer = agent.run(question)
    print(f"\n{answer}\n")

def set_password(email: str):
    """Change an account's password from the server's console."""
    import getpass

    from codesense.auth import get_password_hash, normalize_email, validate_registration
    from codesense.database import SessionLocal, User
    from fastapi import HTTPException
    from sqlalchemy import func

    email = normalize_email(email)
    with SessionLocal() as db:
        user = db.query(User).filter(func.lower(User.email) == email).first()
        if user is None:
            raise ValueError(f"No account is registered for {email}.")
        password = getpass.getpass("New password: ")
        if password != getpass.getpass("Repeat new password: "):
            raise ValueError("The passwords do not match.")
        try:
            validate_registration(email, password)
        except HTTPException as error:
            raise ValueError(error.detail) from error
        user.hashed_password = get_password_hash(password)
        db.commit()
    print("Password changed.")

def main():
    parser = argparse.ArgumentParser(description="CodeSense CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)
    
    index_parser = subparsers.add_parser("index", help="Vector-index a repository")
    index_parser.add_argument("repo_path", help="Path to the repository to index")
    
    graph_index_parser = subparsers.add_parser("graph-index", help="Build a call graph in Neo4j")
    graph_index_parser.add_argument("repo_path", help="Path to the repository to graph-index")
    
    search_parser = subparsers.add_parser("search", help="Semantic search")
    search_parser.add_argument("query", help="Query string")
    
    impact_parser = subparsers.add_parser("impact", help="Dependency impact analysis")
    impact_parser.add_argument("symbol", help="Symbol name to analyze")
    impact_parser.add_argument("--hops", type=int, default=3, help="Max traversal hops (default: 3)")

    query_parser = subparsers.add_parser("query", help="Ask CodeSense a natural language question")
    query_parser.add_argument("question", help="The question to ask")
    
    password_parser = subparsers.add_parser("set-password", help="Change a web account's password")
    password_parser.add_argument("email", help="Email of the account")

    args = parser.parse_args()
    
    if args.command == "index":
        index_repo(args.repo_path)
    elif args.command == "graph-index":
        graph_index_repo(args.repo_path)
    elif args.command == "search":
        search_repo(args.query)
    elif args.command == "impact":
        impact_analysis(args.symbol, args.hops)
    elif args.command == "query":
        query_supervisor(args.question)
    elif args.command == "set-password":
        set_password(args.email)

if __name__ == "__main__":
    try:
        main()
    except ValueError as error:
        sys.exit(f"Error: {error}")
