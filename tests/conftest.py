import os

# Keep tests offline: sector lookups use the static CSV and hardcoded maps.
os.environ.setdefault("DEANFI_SKIP_LIVE_CONSTITUENTS", "1")
