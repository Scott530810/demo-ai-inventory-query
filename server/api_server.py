"""
FastAPI Server for Remote Ambulance Inventory Queries
可從遠端 Windows 11 筆電連線查詢的 API 服務器

運行方式:
    uvicorn server.api_server:app --host 0.0.0.0 --port 8000

遠端訪問:
    http://SPARK_IP:8000/docs
"""

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
import sys
import os
import time
import json
import asyncio
from pathlib import Path

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from ambulance_inventory.config import DatabaseConfig, OllamaConfig
from ambulance_inventory.database import DatabaseClient
from ambulance_inventory.ollama_client import OllamaClient
from ambulance_inventory.query_engine import QueryEngine
from ambulance_inventory.utils.logger import get_logger

# Rate limiting
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

logger = get_logger(__name__)

# Rate limiter
limiter = Limiter(key_func=get_remote_address)

# API Key (optional, set via environment variable)
API_KEY = os.getenv('API_KEY', '')  # Empty = no auth required


class AppError(Exception):
    """統一應用錯誤"""
    def __init__(self, message: str, status_code: int = 500, detail: str = None):
        self.message = message
        self.status_code = status_code
        self.detail = detail or message
        super().__init__(self.message)


# Initialize FastAPI app
app = FastAPI(
    title="Ambulance Inventory Query API",
    description="自然語言查詢救護車設備庫存系統 - 遠端 API 版本",
    version="3.0.0",
    docs_url="/docs",
    redoc_url="/redoc"
)

# Add rate limiter
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS configuration for remote access from Windows 11
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # In production, specify your Windows 11 IP
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# API Key authentication middleware
@app.middleware("http")
async def api_key_middleware(request: Request, call_next):
    """Optional API key authentication"""
    if not API_KEY:
        return await call_next(request)

    # Skip auth for health check, docs, static files, and web UI
    skip_paths = ['/health', '/docs', '/redoc', '/openapi.json', '/web', '/static', '/']
    if any(request.url.path == p or request.url.path.startswith('/static') for p in skip_paths):
        return await call_next(request)

    # Check API key in header or query param
    api_key = request.headers.get('X-API-Key') or request.query_params.get('api_key')
    if api_key != API_KEY:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=401, content={"error": "Invalid or missing API key"})

    return await call_next(request)


# In-memory query history (last 100 queries)
query_history: List[Dict[str, Any]] = []
MAX_HISTORY = 100


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError):
    return QueryResponse(
        question="",
        sql="",
        answer="",
        success=False,
        error=exc.detail
    ).model_dump()


@app.exception_handler(Exception)
async def general_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled error: {type(exc).__name__}: {exc}")
    from fastapi.responses import JSONResponse
    return JSONResponse(
        status_code=500,
        content={"success": False, "error": f"Internal server error: {type(exc).__name__}"}
    )


# Static files for web UI
web_dir = Path(__file__).parent.parent / "web"
if web_dir.exists():
    app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

# Global clients (initialized on startup)
db_client: Optional[DatabaseClient] = None
ollama_client: Optional[OllamaClient] = None
query_engine: Optional[QueryEngine] = None


# Pydantic models
class QueryRequest(BaseModel):
    """查詢請求"""
    question: str = Field(..., description="自然語言問題", min_length=1)
    model: Optional[str] = Field(None, description="使用的模型（可選，不指定則使用當前模型）")
    use_llm_answer: bool = Field(True, description="是否使用 LLM 生成回答（False 則只用程式化格式，更快）")

    class Config:
        json_schema_extra = {
            "example": {
                "question": "請列出所有有庫存的AED除顫器，包含品牌、型號和庫存數量",
                "model": "llama3:70b",
                "use_llm_answer": True
            }
        }


class ModelsResponse(BaseModel):
    """模型列表回應"""
    models: List[str] = Field(..., description="可用模型列表")
    current: str = Field(..., description="當前使用的模型")


class ModelSelectRequest(BaseModel):
    """模型選擇請求"""
    model: str = Field(..., description="要使用的模型名稱")


class TimingInfo(BaseModel):
    """計時資訊"""
    sql_generation: Optional[float] = Field(None, description="SQL 生成耗時（秒）")
    query_execution: Optional[float] = Field(None, description="查詢執行耗時（秒）")
    formatting: Optional[float] = Field(None, description="格式化耗時（秒）")
    llm_response: Optional[float] = Field(None, description="LLM 回答生成耗時（秒）")
    total: Optional[float] = Field(None, description="總耗時（秒）")


class QueryResponse(BaseModel):
    """查詢回應"""
    model_config = {"protected_namespaces": ()}

    question: str = Field(..., description="原始問題")
    sql: str = Field(..., description="生成的 SQL 查詢")
    answer: str = Field(..., description="AI 回答（LLM 生成）")
    answer_formatted: Optional[str] = Field(None, description="程式化格式回答（純文字表格）")
    answer_html: Optional[str] = Field(None, description="HTML 表格格式（完美對齊，推薦用於 Web）")
    results: Optional[List[Dict[str, Any]]] = Field(None, description="原始查詢結果")
    result_count: Optional[int] = Field(None, description="結果筆數")
    model_used: Optional[str] = Field(None, description="實際使用的模型名稱")
    use_llm_answer: Optional[bool] = Field(None, description="是否使用 LLM 生成回答（實際執行的模式）")
    elapsed_time: Optional[float] = Field(None, description="總耗時（秒）")
    timing: Optional[TimingInfo] = Field(None, description="詳細計時資訊")
    success: bool = Field(..., description="查詢是否成功")
    error: Optional[str] = Field(None, description="錯誤訊息（如果有）")


class HealthResponse(BaseModel):
    """健康檢查回應"""
    status: str
    database: bool
    ollama: bool
    model: str
    version: str


class TableInfo(BaseModel):
    """資料表資訊"""
    table_name: str
    columns: List[Dict[str, str]]


@app.on_event("startup")
async def startup_event():
    """服務器啟動時初始化"""
    global db_client, ollama_client, query_engine

    try:
        logger.info("🚀 Initializing API server...")

        # Initialize database client
        db_config = DatabaseConfig.from_env()
        db_client = DatabaseClient(db_config)
        logger.info("✅ Database client initialized")

        # Initialize Ollama client
        ollama_config = OllamaConfig.from_env()
        ollama_client = OllamaClient(ollama_config)
        logger.info(f"✅ Ollama client initialized (model: {ollama_config.model})")

        # Initialize query engine
        query_engine = QueryEngine(db_client, ollama_client)
        logger.info("✅ Query engine initialized")

        logger.info("🎉 API server ready for remote connections!")

    except Exception as e:
        logger.error(f"❌ Failed to initialize server: {e}")
        raise


@app.on_event("shutdown")
async def shutdown_event():
    """服務器關閉時清理"""
    global db_client

    if db_client:
        db_client.close()
        logger.info("Database connection closed")


@app.get("/", tags=["General"])
async def root():
    """根端點 - 重定向到 Web UI"""
    return RedirectResponse(url="/web")


@app.get("/web", tags=["General"])
async def web_ui():
    """Web UI 介面"""
    web_file = Path(__file__).parent.parent / "web" / "index.html"
    if web_file.exists():
        return FileResponse(str(web_file), media_type="text/html")
    return {"error": "Web UI not found", "path": str(web_file)}


@app.get("/api", tags=["General"])
async def api_info():
    """API 資訊"""
    model_name = ollama_client.config.model if ollama_client else "unknown"
    return {
        "message": "Ambulance Inventory Query API",
        "version": "2.1.0",
        "model": model_name,
        "docs": "/docs",
        "health": "/health",
        "web_ui": "/web"
    }


@app.get("/health", response_model=HealthResponse, tags=["General"])
async def health_check():
    """
    健康檢查端點

    檢查資料庫和 Ollama 連接狀態
    """
    try:
        # Check database
        db_ok = db_client.test_connection() if db_client else False

        # Check Ollama
        ollama_ok = ollama_client.test_connection() if ollama_client else False

        model_name = ollama_client.config.model if ollama_client else "unknown"

        status = "healthy" if (db_ok and ollama_ok) else "unhealthy"

        return HealthResponse(
            status=status,
            database=db_ok,
            ollama=ollama_ok,
            model=model_name,
            version="3.0.0"
        )
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        raise HTTPException(status_code=503, detail=f"Service unavailable: {str(e)}")


@app.post("/query", response_model=QueryResponse, tags=["Query"])
@limiter.limit("30/minute")
async def query(request: QueryRequest, req: Request):
    """
    執行自然語言查詢

    接收自然語言問題，生成 SQL，執行查詢，返回回答

    Args:
        request: 包含問題的查詢請求，可選指定模型和輸出模式

    Returns:
        QueryResponse: 包含 SQL、答案等資訊
        - answer: LLM 生成的自然語言回答
        - answer_formatted: 程式化表格格式（快速一致）
        - results: 原始查詢結果（JSON）
    """
    start_time = time.time()

    if not query_engine:
        raise HTTPException(status_code=503, detail="Query engine not initialized")

    # Check Ollama connection first
    if ollama_client and not ollama_client.test_connection():
        return QueryResponse(
            question=request.question,
            sql="",
            answer="",
            answer_formatted=None,
            answer_html=None,
            results=None,
            result_count=None,
            model_used=ollama_client.config.model if ollama_client else None,
            use_llm_answer=request.use_llm_answer,
            elapsed_time=round(time.time() - start_time, 2),
            success=False,
            error="Ollama service is not available. Please ensure Ollama is running on the server."
        )

    try:
        # Determine which model to use (from request or default)
        # NOTE: We pass the model as a parameter, NOT modifying global state
        # This ensures thread-safety for concurrent requests
        default_model = ollama_client.config.model if ollama_client else "unknown"
        actual_model_used = default_model

        if request.model and ollama_client:
            available_models = ollama_client.get_available_models()
            if request.model in available_models:
                actual_model_used = request.model
                logger.info(f"📝 Using requested model: {request.model}")
            else:
                logger.warning(f"⚠️ Requested model '{request.model}' not available, using default: {default_model}")

        logger.info(f"📝 Received query: {request.question} (use_llm_answer={request.use_llm_answer}, model={actual_model_used})")

        # Execute query with mode - pass model as parameter (thread-safe)
        sql, llm_answer, formatted_answer, html_table, raw_results, step_timing = query_engine.query_with_mode(
            request.question,
            use_llm_answer=request.use_llm_answer,
            model=actual_model_used
        )

        # Handle None values (Ollama might have failed silently)
        if sql is None:
            elapsed = round(time.time() - start_time, 2)
            return QueryResponse(
                question=request.question,
                sql="",
                answer="",
                answer_formatted=None,
                answer_html=None,
                results=None,
                result_count=None,
                model_used=actual_model_used,
                use_llm_answer=request.use_llm_answer,
                elapsed_time=elapsed,
                timing=TimingInfo(
                    sql_generation=step_timing.get('sql_generation'),
                    total=elapsed
                ),
                success=False,
                error="Query failed - Ollama may not be responding. Check if Ollama service is running."
            )

        elapsed = round(time.time() - start_time, 2)
        logger.info(f"✅ Query successful, {len(raw_results) if raw_results else 0} results, {elapsed}s")

        # Save to query history
        query_history.insert(0, {
            "question": request.question,
            "sql": sql,
            "result_count": len(raw_results) if raw_results else 0,
            "model": actual_model_used,
            "elapsed_time": elapsed,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
        })
        if len(query_history) > MAX_HISTORY:
            query_history.pop()

        return QueryResponse(
            question=request.question,
            sql=sql,
            answer=llm_answer or "",
            answer_formatted=formatted_answer,
            answer_html=html_table,
            results=raw_results,
            result_count=len(raw_results) if raw_results else 0,
            model_used=actual_model_used,
            use_llm_answer=request.use_llm_answer,
            elapsed_time=elapsed,
            timing=TimingInfo(
                sql_generation=step_timing.get('sql_generation'),
                query_execution=step_timing.get('query_execution'),
                formatting=step_timing.get('formatting'),
                llm_response=step_timing.get('llm_response'),
                total=elapsed
            ),
            success=True,
            error=None
        )

    except Exception as e:
        logger.error(f"❌ Query failed: {e}")
        return QueryResponse(
            question=request.question,
            sql="",
            answer="",
            answer_formatted=None,
            answer_html=None,
            results=None,
            result_count=None,
            model_used=request.model or (ollama_client.config.model if ollama_client else None),
            use_llm_answer=request.use_llm_answer,
            elapsed_time=round(time.time() - start_time, 2),
            success=False,
            error=str(e)
        )


@app.post("/query/stream", tags=["Query"])
@limiter.limit("30/minute")
async def query_stream(request: QueryRequest, req: Request):
    """
    SSE 串流版查詢端點

    即時推送各階段結果（SQL 生成、查詢執行、LLM 回答）
    """
    if not query_engine:
        raise HTTPException(status_code=503, detail="Query engine not initialized")

    async def event_generator():
        start_time = time.time()

        def send_event(event_type: str, data: dict):
            return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

        # Determine model
        default_model = ollama_client.config.model if ollama_client else "unknown"
        actual_model = default_model
        if request.model and ollama_client:
            available = ollama_client.get_available_models()
            if request.model in available:
                actual_model = request.model

        yield send_event("status", {"stage": "sql_generation", "model": actual_model})

        # Step 1: Generate SQL
        t0 = time.time()
        sql = query_engine.generate_sql(request.question, model=actual_model)
        sql_time = round(time.time() - t0, 2)

        if not sql:
            yield send_event("error", {"message": "SQL 生成失敗", "elapsed": round(time.time() - start_time, 2)})
            yield send_event("done", {})
            return

        yield send_event("sql", {"sql": sql, "timing": sql_time})

        # Step 2: Execute query
        yield send_event("status", {"stage": "query_execution"})
        t0 = time.time()
        try:
            results = query_engine.execute_query(sql)
        except Exception as e:
            yield send_event("error", {"message": f"SQL 執行錯誤: {str(e)}"})
            yield send_event("done", {})
            return
        query_time = round(time.time() - t0, 2)

        if results is None:
            yield send_event("error", {"message": "查詢執行失敗"})
            yield send_event("done", {})
            return

        # Step 3: Format results
        t0 = time.time()
        formatted = query_engine.db_client.format_results(results, limit=50)
        html_table = QueryEngine.format_results_html_table(formatted)
        format_time = round(time.time() - t0, 2)

        yield send_event("results", {
            "count": len(results),
            "html_table": html_table,
            "results": formatted,
            "timing": {"query_execution": query_time, "formatting": format_time}
        })

        # Step 4: LLM answer (optional)
        if request.use_llm_answer and results:
            yield send_event("status", {"stage": "llm_response"})
            t0 = time.time()
            llm_answer = query_engine.generate_response(request.question, results, model=actual_model)
            llm_time = round(time.time() - t0, 2)

            yield send_event("answer", {"answer": llm_answer or "", "timing": llm_time})

        total = round(time.time() - start_time, 2)
        yield send_event("done", {
            "total_time": total,
            "model_used": actual_model,
            "timing": {
                "sql_generation": sql_time,
                "query_execution": query_time,
                "formatting": format_time,
                "total": total
            }
        })

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


@app.get("/tables", response_model=List[TableInfo], tags=["Database"])
async def get_tables():
    """
    取得資料表結構資訊

    Returns:
        List[TableInfo]: 所有資料表及其欄位資訊
    """
    if not db_client:
        raise HTTPException(status_code=503, detail="Database client not initialized")

    try:
        tables_info = []

        # Get table schema
        schema_query = """
        SELECT
            table_name,
            column_name,
            data_type,
            is_nullable
        FROM information_schema.columns
        WHERE table_schema = 'public'
        ORDER BY table_name, ordinal_position;
        """

        rows = db_client.execute_query(schema_query)

        # Group by table
        from collections import defaultdict
        tables_dict = defaultdict(list)

        for row in rows:
            tables_dict[row['table_name']].append({
                "column_name": row['column_name'],
                "data_type": row['data_type'],
                "nullable": row['is_nullable']
            })

        # Convert to TableInfo list
        for table_name, columns in tables_dict.items():
            tables_info.append(TableInfo(
                table_name=table_name,
                columns=columns
            ))

        return tables_info

    except Exception as e:
        logger.error(f"Failed to get tables: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get tables: {str(e)}")


@app.get("/demo-queries", tags=["Query"])
async def get_demo_queries():
    """
    取得 Demo 查詢範例

    Returns:
        List[str]: Demo 查詢列表
    """
    demo_queries = [
        "請列出所有有庫存的AED除顫器，包含品牌、型號和庫存數量",
        "請列出所有擔架設備的品牌、型號和庫存數量",
        "請列出單價低於50000元的監視器，包含品牌、型號和價格",
        "請列出庫存數量低於10件的商品，包含產品名稱、分類和庫存數量",
        "請列出所有Philips品牌的產品，包含名稱、型號和單價",
    ]

    return {
        "demo_queries": demo_queries,
        "usage": "使用 POST /query 端點執行這些查詢"
    }


@app.get("/api/history", tags=["Query"])
async def get_query_history(limit: int = Query(20, ge=1, le=100)):
    """
    取得查詢歷史

    Args:
        limit: 返回數量上限

    Returns:
        最近的查詢歷史
    """
    return {
        "history": query_history[:limit],
        "total": len(query_history)
    }


@app.delete("/api/history", tags=["Query"])
async def clear_query_history():
    """清除查詢歷史"""
    query_history.clear()
    return {"success": True, "message": "History cleared"}


@app.get("/api/models", response_model=ModelsResponse, tags=["Models"])
async def get_available_models():
    """
    取得可用的 Ollama 模型列表

    Returns:
        ModelsResponse: 可用模型列表和當前使用的模型
    """
    if not ollama_client:
        raise HTTPException(status_code=503, detail="Ollama client not initialized")

    try:
        models = ollama_client.get_available_models()
        current = ollama_client.config.model

        return ModelsResponse(
            models=models,
            current=current
        )
    except Exception as e:
        logger.error(f"Failed to get models: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get models: {str(e)}")


@app.post("/api/models/select", tags=["Models"])
async def select_model(request: ModelSelectRequest):
    """
    切換使用的 Ollama 模型

    Args:
        request: 包含模型名稱的請求

    Returns:
        切換結果
    """
    global ollama_client, query_engine

    if not ollama_client:
        raise HTTPException(status_code=503, detail="Ollama client not initialized")

    try:
        # Check if model is available
        available_models = ollama_client.get_available_models()

        if request.model not in available_models:
            raise HTTPException(
                status_code=400,
                detail=f"Model '{request.model}' not found. Available: {available_models}"
            )

        # Thread-safe: only update the default model config
        # Individual requests can still override via request.model parameter
        old_model = ollama_client.config.model
        ollama_client.config.model = request.model

        logger.info(f"🔄 Default model switched from {old_model} to {request.model}")

        return {
            "success": True,
            "message": f"Model switched to {request.model}",
            "previous": old_model,
            "current": request.model
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to switch model: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to switch model: {str(e)}")


if __name__ == "__main__":
    import uvicorn

    print("🚀 Starting API Server...")
    print("📖 API Documentation: http://localhost:8000/docs")
    print("🔍 Health Check: http://localhost:8000/health")

    uvicorn.run(
        app,
        host="0.0.0.0",  # Listen on all interfaces for remote access
        port=8000,
        log_level="info"
    )
