"""Engine adapters: one module per engine, same small surface.

Each adapter answers three questions and nothing else:

    build_args(...)   what to put on the engine's command line
    parse(text)       what the engine's log lines say (None when it says nothing)
    capacity(...)     what this machine measured, per (model, kv) pair
"""
