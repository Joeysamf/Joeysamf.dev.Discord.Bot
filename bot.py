"""Backward-compatible launcher delegating to ``erlc_bot.main``."""

from erlc_bot.main import main

if __name__ == "__main__":
    main()
