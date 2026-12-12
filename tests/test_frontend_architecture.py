"""Структурный обзор и пагинация файлов/исходных символов."""
from pathlib import Path
import shutil
import subprocess
import pytest


def test_frontend_architecture():
    """Проверяет уровни, пресеты, полноту страниц и реальные ID исходников."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Для проверки frontend нужен Node.js")
    result = subprocess.run([node, str(Path(__file__).with_name("test_architecture.mjs"))], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "Architecture drilldown and complete pagination PASS" in result.stdout


def test_code_folder_navigation():
    """Checks folder drill-down, original facts, history and the actual SVG factories."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Frontend checks require Node.js")
    result = subprocess.run([node, str(Path(__file__).with_name("test_code_folder_navigation.mjs"))],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_full_map_intent():
    """Runs the production loader with delayed responses and several competing consumers."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Frontend checks require Node.js")
    result = subprocess.run([node, str(Path(__file__).with_name("test_full_map_intent.mjs"))],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_start_map_path_style():
    """Verify reserved start lane, path card surfaces and derived membership without fake calls."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Frontend checks require Node.js")
    result = subprocess.run([node, str(Path(__file__).with_name("test_start_map.mjs"))],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
