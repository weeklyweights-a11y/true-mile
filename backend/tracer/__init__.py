"""Structured event tracing to the SQLite ``trace_log`` table.

Phase 2 ships the persistent SQLite path only; the in-memory trace
buffer described by .cursorrules is a Phase 3 concern (LangGraph
``DispatchState`` will hold in-flight traces). Empty ``__init__``
keeps the namespace package-importable per the project structure.
"""
