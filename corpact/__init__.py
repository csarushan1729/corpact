"""corpact: a corporate actions processing engine.

Pipeline:  sources -> notices -> golden record -> handler plan -> apply (atomic,
journaled) -> verify invariants -> notify.  Every change is reversible.
"""

__version__ = "1.0.0"
