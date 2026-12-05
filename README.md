# models

The model bundle built on the Mac by `make bundle` (`pipeline/bundle.py`): the client prediction engine's
tables fitted from the lake, the delay-alert model, the arrival model's card, and optional compact GBDT.
The hourly site build installs it when it passes release gates and is fresh; the app reads the same files from the published site.
