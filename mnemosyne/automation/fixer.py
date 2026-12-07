"""
Mnemosyne Automation - AutoFixEngine
Implements the 3-step hierarchical bug correction pipeline:
1. Deterministic code transformations (safe lint, unused imports, bare excepts, insecure defaults)
2. Historical fix retrieval and pattern application
3. AI-assisted patch generation via Ollama/LLM with strict bounds and validation
Preserves original code, generates unified diffs, and isolates changes in WorkspaceManager.
"""
import os
import re
import ast
import json
import logging
import urllib.request
from pathlib import Path
from typing import List, Optional, Tuple, Dict, Any
from mnemosyne.automation.models import (
    ScanFinding, PatchDiff, Severity, FixEligibility, DetectorSource
)
from mnemosyne.automation.workspace import WorkspaceManager
from mnemosyne.memory.client import MemoryClient

logger = logging.getLogger(__name__)


class AutoFixEngine:
    """Central engine for generating and applying code corrections."""

    def __init__(self, workspace: WorkspaceManager, memory_client: Optional[MemoryClient] = None, repo_root: Optional[Path] = None):
        self.workspace = workspace
        self.repo_root = repo_root or Path.cwd()
        self.memory_client = memory_client

    def apply_fixes(self, findings: List[ScanFinding], file_path: str) -> Optional[PatchDiff]:
        """Apply deterministic, historical, or AI fixes to a single file in the workspace."""
        try:
            content = self.workspace.read_file(file_path)
        except Exception:
            return None

        original = content
        modified = content
        fix_type = "none"

        # Step 1: Apply Deterministic Fixes
        deterministic_modified, applied_fixes = self._apply_deterministic_fixes(modified, findings)
        if deterministic_modified != modified:
            modified = deterministic_modified
            fix_type = "deterministic"
            for f in findings:
                if any(rule in f.rule_id for rule in ["BARE-EXCEPT", "UNUSED-IMPORT", "SAFE-LOAD", "UNSAFE-YAML"]):
                    f.applied_fix = "Applied deterministic safety transformation"

        # Step 2: Apply Historical Fixes if remaining fixable findings exist
        unfixed = [f for f in findings if not f.applied_fix and f.fix_eligibility == FixEligibility.AUTO_FIXABLE]
        if unfixed and self.memory_client:
            historical_modified, hist_fixes = self._apply_historical_fixes(modified, unfixed, file_path)
            if historical_modified != modified:
                modified = historical_modified
                fix_type = "historical_pattern" if fix_type == "none" else "hybrid"

        # Step 3: AI Patch Generation for remaining eligible bugs
        still_unfixed = [f for f in findings if not f.applied_fix and f.fix_eligibility == FixEligibility.AUTO_FIXABLE]
        if still_unfixed and self._is_ai_available():
            ai_modified = self._generate_ai_patch(modified, still_unfixed, file_path)
            if ai_modified and ai_modified != modified:
                # Basic sanity check: ensure modified python code parses
                if file_path.endswith(".py"):
                    try:
                        ast.parse(ai_modified)
                        modified = ai_modified
                        fix_type = "ai_patch" if fix_type == "none" else "hybrid"
                        for f in still_unfixed:
                            f.applied_fix = "Applied AI-generated patch"
                    except SyntaxError:
                        logger.warning("AI patch introduced syntax error; rejecting candidate")
                else:
                    modified = ai_modified
                    fix_type = "ai_patch"

        if modified != original:
            self.workspace.write_file(file_path, modified)
            patch = self.workspace.compute_diff(file_path)
            patch.fix_type = fix_type
            return patch

        return None

    # -------------------------------------------------------------------------
    # Step 1: Deterministic Transformations
    # -------------------------------------------------------------------------
    def _apply_deterministic_fixes(self, content: str, findings: List[ScanFinding]) -> Tuple[str, List[str]]:
        lines = content.splitlines(keepends=True)
        applied = []

        # 1. Fix bare excepts: 'except:' -> 'except Exception:'
        new_lines = []
        for line in lines:
            bare_match = re.match(r'^(\s*)except\s*:\s*(#.*)?$', line)
            if bare_match:
                indent = bare_match.group(1)
                comment = f" {bare_match.group(2)}" if bare_match.group(2) else ""
                new_lines.append(f"{indent}except Exception:{comment}\n")
                applied.append("Fixed bare except")
            else:
                new_lines.append(line)
        lines = new_lines

        # 2. Fix yaml.load(data) -> yaml.safe_load(data)
        new_lines = []
        for line in lines:
            if "yaml.load(" in line and "Loader" not in line:
                fixed_line = line.replace("yaml.load(", "yaml.safe_load(")
                new_lines.append(fixed_line)
                applied.append("Replaced yaml.load with yaml.safe_load")
            else:
                new_lines.append(line)
        lines = new_lines

        # 3. Fix unused imports: remove single unused import lines
        unused_import_findings = [f for f in findings if f.rule_id == "PY-UNUSED-IMPORT" and f.line_number]
        if unused_import_findings:
            lines_to_remove = set()
            for f in unused_import_findings:
                if f.line_number and 1 <= f.line_number <= len(lines):
                    target_line = lines[f.line_number - 1].strip()
                    # Only remove if it's a simple import statement on its own line
                    if target_line.startswith("import ") or target_line.startswith("from "):
                        lines_to_remove.add(f.line_number - 1)
                        applied.append(f"Removed unused import at line {f.line_number}")

            if lines_to_remove:
                lines = [line for idx, line in enumerate(lines) if idx not in lines_to_remove]

        # 4. Fix unsafe eval() execution -> ast.literal_eval()
        eval_findings = [f for f in findings if "EVAL" in (f.rule_id or "").upper()]
        if eval_findings:
            new_lines = []
            has_ast = any("import ast" in l for l in lines)
            eval_modified = False
            for line in lines:
                if "eval(" in line and "literal_eval" not in line and "def eval" not in line:
                    fixed_l = line.replace("eval(", "ast.literal_eval(")
                    new_lines.append(fixed_l)
                    eval_modified = True
                    applied.append("Replaced unsafe eval() with ast.literal_eval()")
                else:
                    new_lines.append(line)
            if eval_modified:
                lines = new_lines
                if not has_ast:
                    lines.insert(0, "import ast\n")

        # 5. Fix hardcoded secrets pattern: key = "..." -> key = os.getenv("...", "")
        secret_findings = [f for f in findings if "SECRET" in (f.rule_id or "").upper() or "KEY" in (f.rule_id or "").upper()]
        if secret_findings:
            new_lines = []
            has_os = any("import os" in l for l in lines)
            secret_modified = False
            for line in lines:
                sec_match = re.match(r'^(\s*)([A-Za-z0-9_]*(?:key|secret|token|password)[A-Za-z0-9_]*)\s*=\s*["\']([^"\']{6,})["\']\s*(#.*)?$', line, re.IGNORECASE)
                if sec_match:
                    indent = sec_match.group(1)
                    var_name = sec_match.group(2)
                    env_name = var_name.upper()
                    new_lines.append(f'{indent}{var_name} = os.getenv("{env_name}", "")  # Mitigated: loaded from env\n')
                    secret_modified = True
                    applied.append(f"Replaced hardcoded {var_name} with os.getenv")
                else:
                    new_lines.append(line)
            if secret_modified:
                lines = new_lines
                if not has_os:
                    lines.insert(0, "import os\n")

        return "".join(lines), applied

    # -------------------------------------------------------------------------
    # Step 2: Historical Fix Application
    # -------------------------------------------------------------------------
    def _apply_historical_fixes(self, content: str, findings: List[ScanFinding], file_path: str) -> Tuple[str, List[str]]:
        applied = []
        if not self.memory_client:
            return content, applied

        # Query past memories linked to these findings
        for f in findings:
            if not f.matching_memory_ids:
                continue
            for mem_id in f.matching_memory_ids:
                try:
                    rec = None
                    if hasattr(self.memory_client, "get_memory"):
                        rec = self.memory_client.get_memory(mem_id)
                    elif hasattr(self.memory_client, "_records"):
                        rec = self.memory_client._records.get(mem_id)

                    if not rec:
                        continue

                    # If memory has exact root cause & fix pattern, see if applicable
                    meta = getattr(rec, "metadata", {}) or {}
                    fix_desc = meta.get("fix_description", "")
                    if "replace shell=True" in fix_desc.lower() or "shell=false" in fix_desc.lower():
                        if "shell=True" in content:
                            content = content.replace("shell=True", "shell=False")
                            f.applied_fix = f"Applied historical pattern from {mem_id}"
                            applied.append(mem_id)
                except Exception as e:
                    logger.debug(f"Failed to query historical fix for {mem_id}: {e}")

        return content, applied

    # -------------------------------------------------------------------------
    # Step 3: AI-Assisted Patch Generation
    # -------------------------------------------------------------------------
    def _is_ai_available(self) -> bool:
        if os.getenv("MNEMOSYNE_OFFLINE") == "1":
            return False
        from mnemosyne.config import load_config
        config = load_config(self.repo_root)
        openai_key = os.getenv("OPENAI_API_KEY") or os.getenv("LLM_API_KEY") or config.get("llm_api_key")
        if openai_key and openai_key != "ollama":
            return True
        provider = (os.getenv("LLM_PROVIDER") or config.get("llm_provider") or "ollama").lower()
        if provider == "ollama":
            import urllib.request
            try:
                base_url = os.getenv("LLM_ENDPOINT") or config.get("ollama_base_url", "http://127.0.0.1:11434/v1")
                check_url = base_url.replace("://localhost:", "://127.0.0.1:").replace("/v1", "").rstrip("/") + "/api/tags"
                req = urllib.request.Request(check_url, headers={"User-Agent": "Mnemosyne"})
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=1.5) as res:
                    return res.status == 200
            except Exception:
                return False
        return bool(openai_key and openai_key != "ollama")

    def _generate_ai_patch(self, content: str, findings: List[ScanFinding], file_path: str) -> Optional[str]:
        """Request LLM candidate patch for unresolved findings."""
        from mnemosyne.config import load_config
        config = load_config(self.repo_root)
        openai_key = os.getenv("OPENAI_API_KEY") or os.getenv("LLM_API_KEY") or config.get("llm_api_key")
        use_cloud_openai = bool(openai_key and openai_key != "ollama" and os.getenv("LLM_PROVIDER", "").lower() != "ollama")
        model = os.getenv("MNEMOSYNE_LLM_MODEL") or ("gpt-4o-mini" if use_cloud_openai else config.get("llm_model", "llama3.1:8b"))
        base_url = "https://api.openai.com/v1" if use_cloud_openai else (os.getenv("LLM_ENDPOINT") or config.get("ollama_base_url", "http://localhost:11434/v1"))

        issues_summary = "\n".join([
            f"- Line {f.line_number}: [{f.rule_id}] {f.description} (Suggested fix: {f.suggested_fix})"
            for f in findings
        ])

        prompt = f"""You are an automated software engineer repairing a file.
File: {file_path}

Issues detected:
{issues_summary}

Original Code:
```
{content}
```

Instructions:
1. Apply minimal, precise, surgical fixes for the issues detected.
2. Do NOT change unrelated logic or public APIs.
3. Return the COMPLETE repaired file content inside a single ``` codeblock.
4. Output nothing else except the codeblock.
"""

        try:
            url = f"{base_url.rstrip('/')}/chat/completions"
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": "You are an automated code repair assistant. Output only the repaired code inside a single markdown codeblock."},
                    {"role": "user", "content": prompt}
                ],
                "temperature": 0.1,
                "max_tokens": 3000,
            }
            headers = {"Content-Type": "application/json"}
            if openai_key and openai_key != "ollama":
                headers["Authorization"] = f"Bearer {openai_key}"
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
            )
            is_local = "localhost" in base_url or "127.0.0.1" in base_url
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if is_local else urllib.request.build_opener()
            with opener.open(req, timeout=15) as res:
                res_data = json.loads(res.read().decode("utf-8"))
                text = res_data["choices"][0]["message"]["content"]
                # Extract code between triple backticks
                match = re.search(r'```(?:[a-zA-Z]+\n)?(.*?)```', text, re.DOTALL)
                if match:
                    repaired_code = match.group(1).rstrip() + "\n"
                    return repaired_code
        except Exception as e:
            logger.debug(f"AI patch generation failed: {e}")
        return None
