"""B2 replay: deterministic, read-only evaluation over SAVED inputs (MT5 bar export + journal snapshot).

No strategy rules are frozen yet, so the evaluator only emits observe-only decision records with
data-quality flags. It never places, simulates or sizes a trade.
"""
