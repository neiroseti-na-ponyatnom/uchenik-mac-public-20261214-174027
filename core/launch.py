# Suppress SDK version HTTP before the first application/vendor import.
import os
os.environ["OPENTELE_NO_FETCH"] = "1"

from uchenik.__main__ import main
main()
