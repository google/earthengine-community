# Copyright 2026 The Google Earth Engine Community Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Static checks on the notebook and source files."""

import ast
import json
import pathlib

REPO = pathlib.Path(__file__).resolve().parents[1]
HEADER = "Copyright 2026 The Google Earth Engine Community Authors"


def test_notebook_cells_parse_and_use_placeholders():
    nb = json.loads((REPO / "notebooks" / "statewide_mapping.ipynb").read_text())
    code = ["".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]
    assert code, "notebook has no code cells"
    for src in code:
        ast.parse(src)
    joined = "\n".join(code)
    assert 'PROJECT_ID = "YOUR_PROJECT_ID"' in joined
    assert "Copyright 2026 The Earth Engine Community Authors" in code[0]
    assert all(not c.get("outputs") for c in nb["cells"] if c["cell_type"] == "code")


def test_every_source_file_has_license_header():
    files = list((REPO / "src").rglob("*.py")) + list((REPO / "tests").rglob("*.py"))
    files += list((REPO / "configs").glob("*.yaml")) + list((REPO / "docs").glob("*.py")) + [REPO / "pyproject.toml"]
    for path in files:
        assert HEADER in path.read_text(encoding="utf-8"), path


def test_no_em_dashes_or_emoji_in_docs():
    for path in [REPO / "README.md", REPO / "viz" / "README.md"]:
        text = path.read_text(encoding="utf-8")
        assert "\u2014" not in text, path
        assert not any(ord(ch) >= 0x1F300 for ch in text), path


def test_post_snippet_parses_and_fits_budget():
    src = (REPO / "docs" / "post_snippet.py").read_text(encoding="utf-8")
    ast.parse(src)
    body = [ln for ln in src.splitlines() if ln.strip() and not ln.startswith("#")]
    assert len(body) <= 15
    assert "GOOGLE/SATELLITE_EMBEDDING/V1/ANNUAL" in src and "YOUR_PROJECT_ID" in src
