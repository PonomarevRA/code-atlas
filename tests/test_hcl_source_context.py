"""HCL extraction keeps structural names, coordinates and explicit limits."""

import importlib.util
import json

import pytest

from atlas import hcl_source_context as hcl

requires_hcl = pytest.mark.skipif(importlib.util.find_spec('tree_sitter_hcl') is None,
                                  reason='Requires the locked tree-sitter-hcl grammar')


@requires_hcl
def test_top_level_declarations_and_addresses():
    """Use source order, one-based lines and the first reference to each address."""
    source = b'''terraform {
  required_providers {
    aws = { source = "hashicorp/aws" }
  }
}
provider "aws" {}
variable "region" { default = "us-west-2" }
locals { region = var.region }
module "storage" {
  source = "https://example.test/repo"
  region = local.region
}
resource "aws_s3_bucket" "logs" { bucket = module.storage.name }
data "aws_iam_role" "writer" { name = "do-not-return" }
output "url" {
  value = "${aws_s3_bucket.logs.id}/${data.aws_iam_role.writer.name}/${var.region}"
}
'''
    # Exercise credential redaction with synthetic userinfo supplied only at test time.
    source = source.replace(b"example.test", b"fixture:password@example.test")
    facts = hcl.analyze(source)
    assert facts['status'] == 'complete' and not facts['truncated']
    assert [x['kind'] for x in facts['blocks']] == [
        'terraform', 'provider', 'variable', 'locals', 'module', 'resource', 'data', 'output']
    assert facts['blocks'][5] == {'kind': 'resource', 'type': 'aws_s3_bucket', 'name': 'logs', 'line': 13}
    assert facts['references'] == [
        {'address': 'var.region', 'line': 8}, {'address': 'local.region', 'line': 11},
        {'address': 'module.storage', 'line': 13}, {'address': 'aws_s3_bucket.logs', 'line': 16},
        {'address': 'data.aws_iam_role.writer', 'line': 16}]
    text = json.dumps(facts)
    for value in ['password', 'example.test', 'hashicorp', 'us-west', 'do-not-return', '.writer.name']:
        assert value not in text


@requires_hcl
def test_terragrunt_dependency_omits_values_and_lexical_decoys():
    """Strings and comments cannot create false declarations or resource addresses."""
    facts = hcl.analyze(b'''# resource "fake" "example" {}
dependency "cluster" { config_path = "../sensitive" }
inputs = {
  password = "fake.example"
  hostname = dependency.cluster.outputs.endpoint
  label = "var.region"
  unknown = unseen.name
}
''')
    assert facts['blocks'] == [{'kind': 'dependency', 'name': 'cluster', 'line': 2}]
    assert facts['references'] == [{'address': 'dependency.cluster', 'line': 5}]
    assert 'sensitive' not in json.dumps(facts)


@requires_hcl
def test_registry_address_and_unrecognized_labels_are_not_captured():
    """Only simple identifiers from supported declarations enter the snapshot."""
    result = hcl.analyze(b'provider "registry.example.test/company/vendor" {}\nmodule "ok" {}')
    assert result['blocks'] == [{'kind': 'module', 'name': 'ok', 'line': 2}]
    assert result['status'] == 'partial' and result['truncated']
    assert 'company' not in json.dumps(result)


@requires_hcl
def test_invalid_hcl_produces_no_facts():
    """An incomplete syntax tree must never supply names to a healthy node."""
    for raw in [b'variable "before" {}\nresource "a" "b" {', b'variable "hello" {}\0', b'#\xff']:
        result = hcl.analyze(raw)
        assert result['status'] == 'partial'
        assert not result['blocks'] and not result['references']


@requires_hcl
def test_bounded_context_retains_counts_and_whole_names():
    """The list and JSON budgets remain independent even for long names."""
    name = 'a' * 60
    source = '\n'.join(f'resource "{name}" "{name}{i}" {{ x = data.{name}.{name}{i} }}' for i in range(30))
    facts = hcl.analyze(source.encode())
    assert facts['status'] == 'partial' and facts['truncated']
    assert facts['blockCounts'] == {'resource': 30}
    assert len(facts['blocks']) == 12 and len(facts['references']) < 12
    assert all(row['name'] == f'{name}{i}' for i, row in enumerate(facts['blocks']))
    assert len(json.dumps(facts).encode()) <= 3200


def test_missing_binding_is_reported(monkeypatch):
    """A missing grammar affects only HCL, and oversized files never reach the parser."""
    def missing():
        """Simulate the absence of an optional binding."""
        raise ImportError('test')

    monkeypatch.setattr(hcl, '_language', missing)
    assert hcl.analyze(b'locals {}')['status'] == 'unavailable'
    large = hcl.analyze(b'x' * (1024 * 1024 + 1))
    assert large['status'] == 'partial' and large['truncated']
