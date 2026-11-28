import os

# The older tests describe behaviour with instant, tolerance-free speeding detection. The product defaults (4 km/h
# tolerance, 5 s minimum) are covered explicitly in tests/test_realism.py.
os.environ.setdefault("OVERSPEED_TOLERANCE_KMH", "0")
os.environ.setdefault("OVERSPEED_MIN_S", "0")
