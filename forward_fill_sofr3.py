"""SOFR forward-fill entry point; requires dated actual-contract mappings.

The earlier slot-only implementation has been retired. Run with --help for
mapping-based preview/apply or explicit legacy-fill retraction options.
"""

from clean_sofr3_by_expiry import main


if __name__ == "__main__":
    main()
