# Refresh the database-based Fed Funds report and its LGBGG210 worked example.
import sys
from fed_funds_var import main

if __name__ == "__main__":
    sys.argv.append("--once")
    main()
