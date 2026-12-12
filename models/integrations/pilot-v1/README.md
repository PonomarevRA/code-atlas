# Experimental integration model — disabled by default

This bundle contains the reviewed `balanced-v2` sparse classifier from the
11 December 2026 pilot. Atlas does not discover or load it automatically.
Without `CODE_ATLAS_INTEGRATION_MODEL`, the stage returns `status=disabled`.

Модель экспериментальная и по умолчанию отключена. Она предлагает кандидатов
интеграций, сохраняемых отдельно от подтверждённых статических фактов.
Оценки не являются калиброванными вероятностями и не подтверждают runtime-связи.

The model has 42 training and 11 development contexts, with partial manual labels
and unknown-role masks. Training used 20 epochs, learning rate 0.8 and train-only
class balancing. Cache has zero positive training examples and remains unsupported.
The source corpus and manual annotation contexts are not included in this bundle.
Pinned source manifests are in `tools/integration_pilot/manifests/`; training code is
in `tools/integration_pilot/`. Corpus, model and fit-context hashes remain in the reports.
Regeneration requires the separately reviewed annotations; recollecting weak labels
alone does not reproduce these weights.

The prospective manual test contains six files from three unseen families.
At the fixed shadow threshold 0.65: **7 TP / 2 FP / 5 FN**; at evaluation threshold
0.50: **9 TP / 7 FP / 3 FN**. This small test does not establish generalization or
production readiness. HTTP, cache and storage lack positive coverage in this test.
There is no independent calibration set; `calibratedProbability` stays null.

Runtime features cover the first 768 tokens of at most 16,384 characters per file.
Default shadow budgets are 1,200 files, 200 candidates and 8 MiB of source bytes.
Coverage limits remain visible; a file-pattern candidate does not prove an integration.

`manifest.json` pins the model SHA-256, byte length, reports and disabled policy.
`source-provenance.json` reconstructs the recorded 53 train/dev source identities
through a metadata whitelist; it excludes source contexts and annotation anchors.
The collection recipe manifest is a readable reconstruction, not the original run's
JSON bytes; the original collection manifest hash is retained separately.
`THIRD_PARTY_NOTICES.md` retains license evidence for public corpus sources.
Only numeric weights, labels, hashes, public provenance and reports are bundled;
no raw corpus or private checkout data is included.

For a deliberate isolated source-host experiment only:

```sh
export CODE_ATLAS_INTEGRATION_MODEL="$PWD/models/integrations/pilot-v1/model.json"
# Start an isolated Atlas host with its own data directory and rebuild its test map.
# Remove this variable before starting the normal host.
```

See [shadow integration instructions](../../../docs/engineering/integration-shadow.md)
for source fences, budgets, candidate APIs and limitations. The repository MIT license
applies to Atlas code and the generated model; upstream notices retain their own terms.
