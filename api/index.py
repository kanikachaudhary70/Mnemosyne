import os
import sys
from pathlib import Path
from typing import Optional, List, Dict, Any

# Prevent GitPython from failing import when git binary is unavailable (e.g. Vercel)
os.environ.setdefault("GIT_PYTHON_REFRESH", "quiet")

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, BackgroundTasks
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

# Add project root to sys.path so we can import from mnemosyne package
root_dir = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root_dir))

from mnemosyne.memory.client import MemoryClient
from mnemosyne.memory.schemas import BugFixMemory, MemoryType
from mnemosyne.memory.consolidator import MemoryConsolidator
from mnemosyne.utils.security_scanner import SecurityScanner
from mnemosyne.automation.engine import AutomationEngine
from mnemosyne.automation.reporter import AutomationReporter
from mnemosyne.automation.workspace import WorkspaceSecurityError

app = FastAPI(title="Mnemosyne Web API", version="0.1.0")

# Enable CORS for local development
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Helper to get client instance
def get_client() -> MemoryClient:
    return MemoryClient(root_dir)

class BugInput(BaseModel):
    file_path: str
    title: str
    root_cause: str
    fix_description: str
    severity: str = "medium"
    tags: List[str] = []

class RecallInput(BaseModel):
    query: str
    file_context: Optional[str] = None
    top_k: int = 5

class SecurityInput(BaseModel):
    file_path: Optional[str] = None
    diff_text: Optional[str] = None

@app.get("/api/health")
def health_check():
    return {"status": "healthy", "version": "0.1.0"}

@app.get("/api/status")
def get_status():
    try:
        client = get_client()
        memories = client.list_memories()
        bugs = [m for m in memories if m.memory_type == MemoryType.BUG_FIX]
        commits = [m for m in memories if m.memory_type == MemoryType.COMMIT]
        rules = client.get_rules()

        cognee_active = client._init_cognee_if_needed()
        explicit_offline = os.getenv("MNEMOSYNE_OFFLINE") == "1"

        # Check if cloud LLM key or local Ollama server is actually active
        raw_llm_key = os.getenv("OPENAI_API_KEY") or os.getenv("LLM_API_KEY")
        llm_active = bool(raw_llm_key and raw_llm_key != "ollama")
        if not llm_active and not explicit_offline and os.getenv("VERCEL") != "1":
            try:
                import urllib.request
                from mnemosyne.config import load_config
                cfg = load_config(root_dir)
                if (os.getenv("LLM_PROVIDER") or cfg.get("llm_provider") or "ollama").lower() == "ollama":
                    base_url = os.getenv("LLM_ENDPOINT") or cfg.get("ollama_base_url", "http://127.0.0.1:11434/v1")
                    check_url = base_url.replace("://localhost:", "://127.0.0.1:").replace("/v1", "").rstrip("/") + "/api/tags"
                    req = urllib.request.Request(check_url, headers={"User-Agent": "Mnemosyne"})
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    with opener.open(req, timeout=1.5) as res:
                        llm_active = res.status == 200
            except Exception:
                pass

        offline_mode = explicit_offline or (not cognee_active and not llm_active)

        return {
            "total_memories": len(memories),
            "bug_fixes": len(bugs),
            "rule_nodes": len(rules),
            "commit_memories": len(commits),
            "cognee_active": cognee_active,
            "llm_active": llm_active and not explicit_offline,
            "offline_mode": offline_mode
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/remember-bug")
def remember_bug(data: BugInput):
    try:
        client = get_client()
        bug = BugFixMemory(
            file_path=data.file_path,
            title=data.title,
            root_cause=data.root_cause,
            fix_description=data.fix_description,
            severity=data.severity,
            tags=data.tags
        )
        rec = client.remember_bug(bug)
        return {"status": "success", "id": rec.id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/recall")
def recall_memory(data: RecallInput):
    try:
        client = get_client()
        records = client.recall(
            query=data.query,
            file_context=data.file_context,
            top_k=data.top_k
        )
        return {"query": data.query, "results": [r.model_dump() for r in records]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/reflect")
def reflect_rules():
    try:
        client = get_client()
        consolidator = MemoryConsolidator(client)
        rules = consolidator.reflect()
        return {"status": "success", "new_rules_count": len(rules)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/rules")
def get_rules():
    try:
        client = get_client()
        rules = client.get_rules()
        return {"rules": [r.model_dump() for r in rules]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class AutomateRequest(BaseModel):
    source_files: Optional[List[str]] = Field(default_factory=list)
    auto_fix: bool = True
    create_pr: bool = False
    target_branch: str = "main"

class ApplyFixRequest(BaseModel):
    file_path: str
    patched_content: Optional[str] = None

@app.post("/api/scan-security")
def scan_security(data: SecurityInput):
    try:
        client = get_client()
        scanner = SecurityScanner(client)
        
        if data.file_path:
            # Prevent directory traversal
            clean_rel = Path(data.file_path).as_posix().lstrip("/\\")
            if ".." in Path(clean_rel).parts:
                raise HTTPException(status_code=400, detail="Path traversal forbidden")
            file_path = (root_dir / clean_rel).resolve()
            if not str(file_path).startswith(str(root_dir.resolve())):
                raise HTTPException(status_code=400, detail="Target path escapes project root")
            if not file_path.exists():
                raise HTTPException(status_code=400, detail=f"File {data.file_path} not found")
            issues = scanner.scan_file(file_path)
        elif data.diff_text:
            issues = scanner.scan_diff(data.diff_text)
        else:
            raise HTTPException(status_code=400, detail="Must provide either file_path or diff_text")
            
        return {"issues": [i.model_dump() for i in issues]}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ---------------------------------------------------------------------------
# Autonomous Bug Detection & Auto-Fix Endpoints (Phases 2, 3, 5, 8, 9)
# ---------------------------------------------------------------------------

@app.post("/api/upload")
async def upload_files(
    files: List[UploadFile] = File(...),
    auto_fix: bool = Form(True),
    create_pr: bool = Form(False),
    background_tasks: BackgroundTasks = BackgroundTasks(),
):
    """
    Secure file intake endpoint:
    Validates file extensions, size (< 10MB), and paths.
    Creates an isolated workspace and launches autonomous analysis job.
    """
    try:
        engine = AutomationEngine(root_dir)
        payloads: Dict[str, bytes] = {}
        filenames: List[str] = []

        for upload in files:
            filename = Path(upload.filename or "uploaded_file.py").name  # Prevent directory traversal
            content = await upload.read()
            if len(content) > 10 * 1024 * 1024:
                raise HTTPException(status_code=400, detail=f"File {filename} exceeds 10MB limit")
            payloads[filename] = content
            filenames.append(filename)

        job = engine.create_job(source_files=filenames, auto_fix=auto_fix, create_pr=create_pr)

        if os.getenv("VERCEL") == "1":
            # Vercel freezes background threads immediately after response; execute inline
            job = engine.run_job_sync(job.job_id, file_payloads=payloads)
            return {
                "status": job.status.value,
                "job_id": job.job_id,
                "files": filenames,
                "message": "Files scanned and processed",
                "job": AutomationReporter.format_job_summary(job),
            }

        # Run job in background worker locally
        engine.run_job_async(job.job_id, file_payloads=payloads)

        return {
            "status": "queued",
            "job_id": job.job_id,
            "files": filenames,
            "message": "Files received into isolated workspace; scanning started",
        }
    except HTTPException:
        raise
    except WorkspaceSecurityError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/automate")
def trigger_automation(data: AutomateRequest):
    """Trigger automated scan & fix pipeline on specified repository files."""
    try:
        engine = AutomationEngine(root_dir)
        source_files = data.source_files or []
        if not source_files:
            # Check for staged files if none specified
            from mnemosyne.git.inspector import GitInspector
            source_files = GitInspector.get_staged_files(root_dir)

        if not source_files:
            # Fallback to bundled sample/core repository files so autonomous run works out-of-the-box
            fallback_candidates = [
                "demo/sample_project/services/payment_service.py",
                "demo/sample_project/services/user_service.py",
                "mnemosyne/config.py",
            ]
            source_files = [p for p in fallback_candidates if (root_dir / p).exists()][:2]

        if not source_files:
            raise HTTPException(status_code=400, detail="No source files provided or staged. Please upload a file to scan.")

        # Validate that files reside safely within repository
        for sf in source_files:
            clean = Path(sf).as_posix().lstrip("/\\")
            if ".." in Path(clean).parts:
                raise HTTPException(status_code=400, detail=f"Path traversal detected in file: {sf}")

        job = engine.create_job(
            source_files=source_files,
            auto_fix=data.auto_fix,
            create_pr=data.create_pr,
            target_branch=data.target_branch,
        )

        if os.getenv("VERCEL") == "1":
            job = engine.run_job_sync(job.job_id)
            return {
                "status": job.status.value,
                "job_id": job.job_id,
                "source_files": source_files,
                "message": "Automation job completed",
                "job": AutomationReporter.format_job_summary(job),
            }

        engine.run_job_async(job.job_id)

        return {
            "status": "queued",
            "job_id": job.job_id,
            "source_files": source_files,
            "message": "Automation job initiated in background",
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/jobs")
def list_automation_jobs():
    """List recent automation jobs for the dashboard history panel."""
    try:
        engine = AutomationEngine(root_dir)
        jobs = engine.list_jobs()
        return {"jobs": [AutomationReporter.format_job_summary(j) for j in jobs[:20]]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/jobs/{job_id}")
def get_job_status(job_id: str):
    """Retrieve real-time telemetry, findings, verification, and PR results for a job."""
    try:
        engine = AutomationEngine(root_dir)
        job = engine.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
        return AutomationReporter.format_job_summary(job)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/jobs/{job_id}/apply")
def apply_verified_patch(job_id: str, data: ApplyFixRequest):
    """Apply a verified patch from a completed job directly into working copy."""
    try:
        engine = AutomationEngine(root_dir)
        job = engine.get_job(job_id)
        patched_text = data.patched_content
        if job:
            matching_patch = next((p for p in job.patches if p.file_path == data.file_path), None)
            if matching_patch:
                patched_text = matching_patch.patched_content

        if patched_text is None:
            if not job:
                raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
            raise HTTPException(status_code=404, detail=f"No patch found for {data.file_path} in job {job_id}")

        clean = Path(data.file_path).as_posix().lstrip("/\\")
        if ".." in Path(clean).parts:
            raise HTTPException(status_code=400, detail="Path traversal detected")

        if os.getenv("VERCEL") == "1":
            from mnemosyne.config import get_mnemosyne_dir
            sandbox_root = (get_mnemosyne_dir(root_dir) / "applied_patches").resolve()
            dest = (sandbox_root / clean).resolve()
            if not str(dest).startswith(str(sandbox_root)):
                raise HTTPException(status_code=400, detail="Target path escapes sandbox root")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(patched_text, encoding="utf-8")
            return {
                "status": "success",
                "message": f"Verified patch staged for {data.file_path} (Vercel serverless sandbox)",
                "patched_content": patched_text,
            }

        dest = (root_dir / clean).resolve()
        if not str(dest).startswith(str(root_dir.resolve())):
            raise HTTPException(status_code=400, detail="Target path escapes project root")

        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(patched_text, encoding="utf-8")

        return {"status": "success", "message": f"Verified patch applied to {data.file_path}"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/graph-data")
def get_graph_data():
    try:
        client = get_client()
        memories = client.list_memories()
        rules = client.get_rules()
        
        nodes: List[Dict[str, Any]] = []
        links: List[Dict[str, Any]] = []
        seen_nodes = set()
        
        # Add root tenant node
        nodes.append({"id": "tenant_root", "label": "Mnemosyne Memory", "type": "tenant"})
        seen_nodes.add("tenant_root")
        
        # Track file nodes to prevent duplicate file nodes and link them
        file_nodes = set()
        
        for mem in memories:
            if mem.file_path:
                file_id = f"file_{mem.file_path}"
                if file_id not in seen_nodes:
                    nodes.append({
                        "id": file_id,
                        "label": mem.file_path,
                        "type": "file",
                        "details": {"Path": mem.file_path}
                    })
                    seen_nodes.add(file_id)
                    # Link file to tenant root
                    links.append({"source": "tenant_root", "target": file_id, "relation": "CONTAINS"})
                file_nodes.add(file_id)

            # Add memory node
            node_id = mem.id
            if node_id not in seen_nodes:
                details = {
                    "Type": mem.memory_type.value,
                    "Title": mem.title,
                    "Timestamp": mem.timestamp
                }
                if mem.memory_type == MemoryType.BUG_FIX:
                    details["Root Cause"] = mem.metadata.get("root_cause", "")
                    details["Fix Description"] = mem.metadata.get("fix_description", "")
                    details["Severity"] = mem.metadata.get("severity", "medium")
                
                nodes.append({
                    "id": node_id,
                    "label": mem.title,
                    "type": mem.memory_type.value,
                    "details": details
                })
                seen_nodes.add(node_id)
                
                # Link memory node to its file
                if mem.file_path:
                    links.append({"source": f"file_{mem.file_path}", "target": node_id, "relation": "AFFECTS"})
                else:
                    links.append({"source": "tenant_root", "target": node_id, "relation": "CONTAINS"})

        for rule in rules:
            meta = rule.metadata or {}
            rule_title = meta.get("rule_title") or getattr(rule, "title", "Consolidated Rule")
            rule_id = rule.id or f"rule_{hash(rule_title)}"
            if rule_id not in seen_nodes:
                conf = meta.get("confidence", 0.9)
                nodes.append({
                    "id": rule_id,
                    "label": rule_title,
                    "type": "rule",
                    "details": {
                        "Rule": meta.get("description") or getattr(rule, "content", ""),
                        "Domain": meta.get("domain", "general"),
                        "Confidence": f"{float(conf) * 100:.1f}%"
                    }
                })
                seen_nodes.add(rule_id)

                # Link rules to their source bug memories (provenance)
                for bug_id in meta.get("origin_memory_ids", []):
                    if bug_id in seen_nodes:
                        links.append({"source": bug_id, "target": rule_id, "relation": "GENERALIZES_TO"})

                # Link rules to files where it applies
                for f_path in meta.get("provenance_files", []):
                    f_id = f"file_{f_path}"
                    if f_id in seen_nodes:
                        links.append({"source": rule_id, "target": f_id, "relation": "APPLIES_TO"})

                if not meta.get("origin_memory_ids") and not meta.get("provenance_files"):
                    links.append({"source": "tenant_root", "target": rule_id, "relation": "CONTAINS"})

        return {"nodes": nodes, "links": links}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

from fastapi.responses import HTMLResponse, FileResponse
from fastapi import Response
from api.static_assets import HTML_CONTENT, CSS_CONTENT, JS_CONTENT

@app.get("/", response_class=HTMLResponse)
def get_index():
    candidates = [
        root_dir / "public" / "index.html",
        root_dir / "index.html",
        root_dir / "Mnemosyne-main" / "public" / "index.html",
        root_dir.parent / "index.html",
        root_dir.parent / "public" / "index.html",
    ]
    for c in candidates:
        if c.exists():
            try:
                return HTMLResponse(content=c.read_text(encoding="utf-8"))
            except Exception:
                pass
    return HTMLResponse(content=HTML_CONTENT)

@app.get("/styles.css")
@app.get("/style.css")
def get_css():
    candidates = [
        root_dir / "public" / "styles.css",
        root_dir / "public" / "style.css",
        root_dir / "styles.css",
        root_dir / "Mnemosyne-main" / "public" / "styles.css",
        root_dir.parent / "styles.css",
        root_dir.parent / "public" / "styles.css",
    ]
    for c in candidates:
        if c.exists():
            try:
                return Response(content=c.read_text(encoding="utf-8"), media_type="text/css")
            except Exception:
                pass
    return Response(content=CSS_CONTENT, media_type="text/css")

@app.get("/main.js")
@app.get("/app.js")
def get_js():
    candidates = [
        root_dir / "public" / "main.js",
        root_dir / "public" / "app.js",
        root_dir / "main.js",
        root_dir / "Mnemosyne-main" / "public" / "main.js",
        root_dir.parent / "main.js",
        root_dir.parent / "public" / "main.js",
    ]
    for c in candidates:
        if c.exists():
            try:
                return Response(content=c.read_text(encoding="utf-8"), media_type="application/javascript")
            except Exception:
                pass
    return Response(content=JS_CONTENT, media_type="application/javascript")

@app.get("/assets/{asset_name:path}")
def get_asset(asset_name: str):
    asset_path = root_dir / "public" / "assets" / asset_name
    if not asset_path.exists():
        asset_path = root_dir / "assets" / asset_name
    if asset_path.exists():
        media_type = "image/webp" if asset_name.endswith(".webp") else "application/octet-stream"
        return FileResponse(asset_path, media_type=media_type)
    raise HTTPException(status_code=404, detail="Asset not found")

@app.get("/fonts/{font_name:path}")
def get_font(font_name: str):
    font_path = root_dir / "public" / "fonts" / font_name
    if not font_path.exists():
        font_path = root_dir / "fonts" / font_name
    if font_path.exists():
        media_type = "font/woff2" if font_name.endswith(".woff2") else "application/octet-stream"
        return FileResponse(font_path, media_type=media_type)
    raise HTTPException(status_code=404, detail="Font not found")


