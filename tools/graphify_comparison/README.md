# Historical extractor comparisons

Only the developer benchmarks and regression fixtures in this checkout use this
adapter. Atlas does not install or load it when building or reading a map.
Use a separate Python environment for comparisons. From the Atlas root run

```sh
python -m pip install -r requirements.lock -r resources/integrations/graphify/requirements.in
python -m pytest -q tests/test_graphify_chunks.py tests/test_graphify_integration.py
```

The native HTTP checks still need the Code Tree CLI and library.
See [installation](../../docs/install.en.md). The historical scripts are in
`resources/integrations/graphify` and share parser helpers in `resources/parser-views`.
