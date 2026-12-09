"""
Metrics collection and dashboard for Reality Router system
"""

import json
import logging
import os
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from src.models.database import ModelPerformance, RoutingLog, get_db, utcnow
from src.utils.logger import setup_logger

logger = setup_logger(__name__)

router = APIRouter()


class MetricEntry(BaseModel):
    """Single metric entry"""

    timestamp: str
    model_id: str
    cost: float
    time: float
    probability: float
    success: bool
    query: str
    model_name: Optional[str] = None
    expected_utility: Optional[float] = None


class MetricsSummary(BaseModel):
    """Summary of metrics"""

    total_requests: int
    total_cost: float
    total_prompt_tokens: int
    total_completion_tokens: int
    total_tokens: int
    average_cost: float
    average_time: float
    average_utility: float
    potential_max_cost: float
    success_rate: float
    models: Dict[str, Dict]
    agents: Dict[str, Dict]
    recent_events: List[Dict]
    timestamp: str
    api_key_alerts: Optional[List[Dict]] = None


class ModelMetrics(BaseModel):
    """Model performance metrics"""

    model_id: str
    model_name: str
    total_requests: int
    total_cost: float
    average_time: float
    success_rate: float
    last_updated: str


class MetricsCollector:
    """Collects and manages routing metrics"""

    def __init__(self):
        """Initialize metrics collector"""
        self.metrics_storage = []

    def collect_routing_metrics(
        self,
        db: Session,
        model_id: str,
        model_name: str,
        expected_utility: float,
        cost: float,
        time: float,
        probability: float,
        success: bool,
        query: str,
        strategy: str = None,
        agent_id: str = "default",
        response_text: str = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        request_payload: str = None,
        response_payload: str = None,
        routing_context: str = None,
        confidence: float = None,
        entropy: float = None,
        logprobs_mean: float = None,
        logprobs_std: float = None,
        first_token_logprob: float = None,
        first_token_top_logprobs: str = None,
        second_token_logprob: float = None,
        second_token_top_logprobs: str = None,
        potential_cost: float = None,
        conversation_key: str = None,
        turn_fingerprint: str = None,
    ):
        """
        Collect routing metrics and update model performance in database
        """
        try:
            # Create a new routing log entry
            log_entry = RoutingLog(
                timestamp=utcnow(),
                model_id=model_id,
                model_name=model_name,
                expected_utility=expected_utility,
                cost=cost,
                time=time,
                probability=probability,
                success=success,
                query=query[:1000] if query else None,
                strategy=strategy,
                agent_id=agent_id,
                response_text=response_text[:1000] if response_text else None,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                request_payload=request_payload,
                response_payload=response_payload,
                routing_context=routing_context,
                confidence=confidence,
                entropy=entropy,
                logprobs_mean=logprobs_mean,
                logprobs_std=logprobs_std,
                first_token_logprob=first_token_logprob,
                first_token_top_logprobs=first_token_top_logprobs,
                second_token_logprob=second_token_logprob,
                second_token_top_logprobs=second_token_top_logprobs,
                potential_cost=potential_cost if potential_cost is not None else cost,
                conversation_key=conversation_key,
                turn_fingerprint=turn_fingerprint,
            )

            db.add(log_entry)

            # Update aggregate model performance
            self.update_model_performance(db, model_id, model_name, time, cost, success)

            db.commit()
            logger.info(f"Collected metrics for model {model_id} (Success: {success})")
            return log_entry

        except Exception as e:
            logger.error(f"Error collecting metrics: {str(e)}")
            db.rollback()

    def update_model_performance(
        self,
        db: Session,
        model_id: str,
        model_name: str,
        time: float,
        cost: float,
        success: bool,
    ):
        """Update aggregate performance metrics for a model"""
        perf = (
            db.query(ModelPerformance)
            .filter(ModelPerformance.model_id == model_id)
            .first()
        )

        if not perf:
            perf = ModelPerformance(
                model_id=model_id,
                model_name=model_name,
                total_requests=1,
                success_rate=1.0 if success else 0.0,
                average_time=time,
                total_cost=cost,
                last_updated=utcnow(),
            )
            db.add(perf)
        else:
            # Update moving average and counts
            n = perf.total_requests
            perf.total_requests += 1

            # Update success rate
            success_val = 1.0 if success else 0.0
            perf.success_rate = (perf.success_rate * n + success_val) / (n + 1)

            # Update average time
            perf.average_time = (perf.average_time * n + time) / (n + 1)

            # Update total cost
            perf.total_cost += cost
            perf.last_updated = utcnow()


metrics_collector = MetricsCollector()


@router.get("/summary")
async def get_metrics_summary(window: Optional[str] = "all", db: Session = Depends(get_db)):
    """
    Get summary of routing metrics from database
    """
    try:
        # Project only scalar columns needed for summary aggregation to avoid
        # loading large payload/text/features blobs across the entire table.
        query = db.query(
            RoutingLog.model_id,
            RoutingLog.model_name,
            RoutingLog.agent_id,
            RoutingLog.cost,
            RoutingLog.potential_cost,
            RoutingLog.time,
            RoutingLog.expected_utility,
            RoutingLog.probability,
            RoutingLog.success,
            RoutingLog.prompt_tokens,
            RoutingLog.completion_tokens,
            RoutingLog.total_tokens,
            RoutingLog.user_sentiment,
        )
        
        if window == "24h":
            since = utcnow() - timedelta(hours=24)
            query = query.filter(RoutingLog.timestamp >= since)
        elif window == "7d":
            since = utcnow() - timedelta(days=7)
            query = query.filter(RoutingLog.timestamp >= since)
        elif window == "30d":
            since = utcnow() - timedelta(days=30)
            query = query.filter(RoutingLog.timestamp >= since)
            
        logs = query.all()

        if not logs:
            return MetricsSummary(
                total_requests=0,
                total_cost=0.0,
                total_prompt_tokens=0,
                total_completion_tokens=0,
                total_tokens=0,
                average_cost=0.0,
                average_time=0.0,
                average_utility=0.0,
                potential_max_cost=0.0,
                success_rate=0.0,
                models={},
                agents={},
                recent_events=[],
                timestamp=utcnow().isoformat(),
                api_key_alerts=None,
            )

        # Calculate statistics
        total_requests = len(logs)
        total_cost = sum(log.cost for log in logs)
        total_prompt_tokens = sum(log.prompt_tokens or 0 for log in logs)
        total_completion_tokens = sum(log.completion_tokens or 0 for log in logs)
        total_tokens = sum(log.total_tokens or 0 for log in logs)
        total_time = sum(log.time for log in logs)
        total_utility = sum(log.expected_utility or 0.0 for log in logs)
        success_count = sum(1 for log in logs if log.success)

        # Group by model and agent
        model_stats = {}
        agent_stats = {}
        for log in logs:
            # Model grouping
            model_id = log.model_id
            if model_id not in model_stats:
                model_stats[model_id] = {
                    "name": log.model_name,
                    "requests": 0,
                    "total_cost": 0.0,
                    "total_prompt_tokens": 0,
                    "total_completion_tokens": 0,
                    "total_tokens": 0,
                    "total_time": 0.0,
                    "success_count": 0,
                    "total_utility": 0.0,
                    "positive_feedback_count": 0,
                    "feedback_count": 0,
                    "raw_costs": [],
                    "raw_times": [],
                    "raw_probs": [],
                }
            model_stats[model_id]["requests"] += 1
            model_stats[model_id]["total_cost"] += log.cost
            model_stats[model_id]["total_prompt_tokens"] += log.prompt_tokens or 0
            model_stats[model_id]["total_completion_tokens"] += (
                log.completion_tokens or 0
            )
            model_stats[model_id]["total_tokens"] += log.total_tokens or 0
            model_stats[model_id]["total_time"] += log.time
            model_stats[model_id]["total_utility"] += log.expected_utility or 0.0
            model_stats[model_id]["raw_costs"].append(log.cost)
            model_stats[model_id]["raw_times"].append(log.time)
            model_stats[model_id]["raw_probs"].append(log.probability)
            if log.success:
                model_stats[model_id]["success_count"] += 1

            if log.user_sentiment:
                sentiment = (log.user_sentiment or "").strip().lower()
                POSITIVE_FEEDBACK_SENTIMENTS = {"happy", "observation_success", "observation_progress"}
                NEGATIVE_FEEDBACK_SENTIMENTS = {"unhappy", "observation_failure", "observation_stagnation"}
                if sentiment in POSITIVE_FEEDBACK_SENTIMENTS or sentiment in NEGATIVE_FEEDBACK_SENTIMENTS:
                    model_stats[model_id]["feedback_count"] += 1
                    if sentiment in POSITIVE_FEEDBACK_SENTIMENTS:
                        model_stats[model_id]["positive_feedback_count"] += 1

            # Agent grouping
            a_id = log.agent_id or "default"
            if a_id not in agent_stats:
                agent_stats[a_id] = {
                    "requests": 0,
                    "total_cost": 0.0,
                    "total_tokens": 0,
                    "success_count": 0,
                }
            agent_stats[a_id]["requests"] += 1
            agent_stats[a_id]["total_cost"] += log.cost
            agent_stats[a_id]["total_tokens"] += log.total_tokens or 0
            if log.success:
                agent_stats[a_id]["success_count"] += 1

        import numpy as np

        for m_id, stats in model_stats.items():
            for key, stat_key in [
                ("raw_costs", "cost_stats"),
                ("raw_times", "time_stats"),
                ("raw_probs", "prob_stats"),
            ]:
                data = stats.pop(key)
                if data:
                    stats[stat_key] = {
                        "min": float(np.min(data)),
                        "p10": float(np.percentile(data, 10)),
                        "q1": float(np.percentile(data, 25)),
                        "median": float(np.median(data)),
                        "q3": float(np.percentile(data, 75)),
                        "p90": float(np.percentile(data, 90)),
                        "max": float(np.max(data)),
                    }
                else:
                    stats[stat_key] = {
                        "min": 0,
                        "p10": 0,
                        "q1": 0,
                        "median": 0,
                        "q3": 0,
                        "p90": 0,
                        "max": 0,
                    }

        # Calculate averages
        avg_cost = total_cost / total_requests if total_requests > 0 else 0.0
        avg_time = total_time / total_requests if total_requests > 0 else 0.0
        avg_utility = total_utility / total_requests if total_requests > 0 else 0.0
        success_rate = success_count / total_requests if total_requests > 0 else 0.0

        # Calculate potential max cost
        potential_max_cost = sum(
            (
                log.potential_cost
                if getattr(log, "potential_cost", None) is not None
                else log.cost
            )
            for log in logs
        )

        # Get recent events (last 5) without loading large request/response/feature blobs
        recent_logs = (
            db.query(
                RoutingLog.timestamp,
                RoutingLog.success,
                RoutingLog.agent_id,
                RoutingLog.model_name,
                RoutingLog.model_id,
                RoutingLog.time,
                RoutingLog.cost,
                RoutingLog.expected_utility,
                RoutingLog.prompt_tokens,
                RoutingLog.completion_tokens,
                RoutingLog.total_tokens,
                RoutingLog.routing_context,
            )
            .order_by(RoutingLog.timestamp.desc())
            .limit(5)
            .all()
        )
        recent_events = []
        for log in recent_logs:
            event = {
                "timestamp": log.timestamp.strftime("%Y-%m-%d %H:%M:%S")
                if log.timestamp
                else None,
                "success": log.success,
                "agent_id": log.agent_id or "default",
                "model_name": log.model_name,
                "model_id": log.model_id,
                "time": log.time,
                "cost": log.cost,
                "expected_utility": log.expected_utility or 0.0,
                "prompt_tokens": log.prompt_tokens or 0,
                "completion_tokens": log.completion_tokens or 0,
                "total_tokens": log.total_tokens or 0,
                "routing_context": json.loads(log.routing_context)
                if log.routing_context
                else [],
            }
            recent_events.append(event)

        # Check for recent API Key, authentication, or billing failures
        api_key_alerts = []
        try:
            failed_logs = (
                db.query(
                    RoutingLog.model_id,
                    RoutingLog.model_name,
                    RoutingLog.timestamp,
                    RoutingLog.response_payload,
                )
                .filter(RoutingLog.success == False)
                .order_by(RoutingLog.timestamp.desc())
                .limit(20)
                .all()
            )
            seen_models = set()
            for log in failed_logs:
                payload_str = log.response_payload or ""
                payload_lower = payload_str.lower()
                
                # Dynamic classification logic
                category = "generic"
                is_alert = False
                
                if "max_tokens" in payload_lower or "context_length" in payload_lower or "too large" in payload_lower or "completion_tokens" in payload_lower:
                    category = "token_limit"
                    is_alert = True
                elif "rate_limit" in payload_lower or "429" in payload_lower or "too many requests" in payload_lower:
                    category = "rate_limit"
                    is_alert = True
                elif any(kw in payload_lower for kw in ["401", "402", "unauthorized", "api key", "billing", "quota", "payment", "incorrect api key", "credentials", "authentication", "unauthenticated"]):
                    category = "credentials"
                    is_alert = True
                
                if is_alert and log.model_id not in seen_models:
                    seen_models.add(log.model_id)
                    api_key_alerts.append({
                        "model_id": log.model_id,
                        "model_name": log.model_name,
                        "category": category,
                        "timestamp": log.timestamp.strftime("%Y-%m-%d %H:%M:%S") if log.timestamp else None,
                        "error_message": payload_str[:150] + "..." if len(payload_str) > 150 else payload_str
                    })
        except Exception as alert_err:
            logger.error(f"Error checking for API key alerts: {alert_err}")

        return MetricsSummary(
            total_requests=total_requests,
            total_cost=total_cost,
            total_prompt_tokens=total_prompt_tokens,
            total_completion_tokens=total_completion_tokens,
            total_tokens=total_tokens,
            average_cost=avg_cost,
            average_time=avg_time,
            average_utility=avg_utility,
            potential_max_cost=potential_max_cost,
            success_rate=success_rate,
            models=model_stats,
            agents=agent_stats,
            recent_events=recent_events,
            timestamp=utcnow().isoformat(),
            api_key_alerts=api_key_alerts or None,
        )
    except Exception as e:
        logger.error(f"Error getting metrics summary: {str(e)}")
        raise HTTPException(
            status_code=500, detail=f"Error retrieving metrics summary: {str(e)}"
        )


@router.get("/models")
async def get_model_metrics(db: Session = Depends(get_db)):
    """
    Get metrics for all models
    """
    try:
        perf_records = db.query(ModelPerformance).all()

        model_metrics = []
        for record in perf_records:
            model_metrics.append(
                {
                    "model_id": record.model_id,
                    "model_name": record.model_name,
                    "total_requests": record.total_requests,
                    "total_cost": record.total_cost,
                    "average_time": record.average_time,
                    "success_rate": record.success_rate,
                    "last_updated": record.last_updated.isoformat()
                    if record.last_updated
                    else None,
                }
            )

        return model_metrics
    except Exception as e:
        logger.error(f"Error getting model metrics: {str(e)}")
        raise HTTPException(
            status_code=500, detail=f"Error retrieving model metrics: {str(e)}"
        )


@router.get("/history")
async def get_metrics_history(limit: int = 100, db: Session = Depends(get_db)):
    """
    Get recent routing metrics history from database (scalar-projected, bounded).
    """
    try:
        capped_limit = max(1, min(int(limit), 1000))
        rows = (
            db.query(
                RoutingLog.id,
                RoutingLog.timestamp,
                RoutingLog.model_id,
                RoutingLog.model_name,
                RoutingLog.agent_id,
                RoutingLog.expected_utility,
                RoutingLog.cost,
                RoutingLog.potential_cost,
                RoutingLog.time,
                RoutingLog.probability,
                RoutingLog.success,
                RoutingLog.prompt_tokens,
                RoutingLog.completion_tokens,
                RoutingLog.total_tokens,
                RoutingLog.strategy,
                RoutingLog.user_sentiment,
                RoutingLog.conversation_key,
                RoutingLog.reality_check_id,
            )
            .order_by(RoutingLog.timestamp.desc(), RoutingLog.id.desc())
            .limit(capped_limit)
            .all()
        )
        return [
            {
                "id": r.id,
                "timestamp": r.timestamp.isoformat() if r.timestamp else None,
                "model_id": r.model_id,
                "model_name": r.model_name,
                "agent_id": r.agent_id or "default",
                "expected_utility": r.expected_utility or 0.0,
                "cost": r.cost,
                "potential_cost": r.potential_cost,
                "time": r.time,
                "probability": r.probability,
                "success": r.success,
                "prompt_tokens": r.prompt_tokens or 0,
                "completion_tokens": r.completion_tokens or 0,
                "total_tokens": r.total_tokens or 0,
                "strategy": r.strategy,
                "user_sentiment": r.user_sentiment,
                "conversation_key": r.conversation_key,
                "reality_check_id": r.reality_check_id,
            }
            for r in rows
        ]
    except Exception as e:
        logger.error(f"Error getting metrics history: {str(e)}")
        raise HTTPException(
            status_code=500, detail=f"Error retrieving metrics history: {str(e)}"
        )


@router.post("/log")
async def log_metric(entry: MetricEntry, db: Session = Depends(get_db)):
    """
    Log a metric entry to database
    """
    try:
        db_entry = RoutingLog(
            timestamp=datetime.fromisoformat(entry.timestamp),
            model_id=entry.model_id,
            model_name=entry.model_name or entry.model_id,
            expected_utility=entry.expected_utility if entry.expected_utility is not None else 0.0,
            cost=entry.cost,
            time=entry.time,
            probability=entry.probability,
            success=entry.success,
            query=entry.query,
        )

        db.add(db_entry)
        db.commit()
        db.refresh(db_entry)

        logger.info(f"Logged metric for model {entry.model_id}")
        return {
            "status": "success",
            "message": "Metric logged successfully",
            "id": db_entry.id,
        }
    except Exception as e:
        logger.error(f"Error logging metric: {str(e)}")
        return {"status": "error", "message": str(e)}


class PreferenceUpdate(BaseModel):
    value: int


@router.get("/preferences")
async def get_preferences():
    from src.router.core import router_core

    calc = router_core.utility_calculator
    alpha = calc.cost_sensitivity
    beta = calc.time_sensitivity

    if alpha >= beta:
        ratio = alpha / max(beta, 1e-6)
        ratio = max(1.0, min(100.0, ratio))
        value = 50 * (100 - ratio) / 99
    else:
        ratio = beta / max(alpha, 1e-6)
        ratio = max(1.0, min(100.0, ratio))
        value = 50 + 50 * (ratio - 1) / 99

    return {"value": int(value)}


@router.post("/preferences")
async def update_preferences(pref: PreferenceUpdate):
    val = max(0, min(100, pref.value))

    if val <= 50:
        ratio = 100 - (99 * val / 50.0)
        alpha = ratio
        beta = 1.0
    else:
        ratio = 1 + (99 * (val - 50) / 50.0)
        alpha = 1.0
        beta = ratio

    from src.router.core import router_core

    if hasattr(router_core, "utility_calculator"):
        router_core.utility_calculator.cost_sensitivity = alpha
        router_core.utility_calculator.time_sensitivity = beta

    return {"status": "success", "alpha": alpha, "beta": beta}


class StrategyRequest(BaseModel):
    strategy: str


@router.get("/strategy")
async def get_strategy_endpoint():
    from src.config.settings import get_settings

    settings = get_settings()
    current = getattr(settings, "default_strategy", "expected_utility")
    mode = "ladder" if current == "tiered_assessment" else "snap"
    return {"strategy": current, "mode": mode}


@router.post("/strategy")
async def update_strategy_endpoint(req: StrategyRequest):
    from src.config.settings import update_default_strategy

    update_default_strategy(req.strategy)
    from src.router.core import router_core

    router_core.reload()
    return {"status": "success"}


@router.post("/reset")
async def reset_database(db: Session = Depends(get_db)):
    try:
        from src.models.database import RoutingLog, ModelPerformance
        # Delete logs
        db.query(RoutingLog).delete()
        # Reset model stats / accumulated metrics
        db.query(ModelPerformance).delete()
        db.commit()
        return {"status": "success", "message": "Database cleared successfully!"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to reset: {str(e)}")


class ModelPreferenceRequest(BaseModel):
    model_id: str
    value: float


@router.get("/models/all")
async def get_all_models():
    from src.config.settings import get_settings
    from src.router.core import router_core
    from src.utils.model_info import model_info_manager

    settings = get_settings()
    prefs = getattr(settings, "model_preferences", {})
    all_discovered = getattr(router_core, "all_discovered_models", [])
    active_pool = router_core.models

    models = []
    for m in all_discovered:
        m_copy = m.copy()
        m_id = m["id"]
        pref = prefs.get(m_id)

        # Inject extra info for tooltips
        description = model_info_manager.get_model_description(m_id)
        if m_id in active_pool:
            info = active_pool[m_id]
            m_copy["details"] = {
                "description": description,
                "prompt_cost": f"${info.get('prompt_cost', 0):.6f}/1k",
                "completion_cost": f"${info.get('completion_cost', 0):.6f}/1k",
                "max_tokens": info.get("max_tokens", "Unknown"),
                "supports_tools": "Yes"
                if info.get("supports_function_calling")
                else "No",
                "supports_logprobs": "Yes" if info.get("supports_logprobs") else "No",
            }
        else:
            m_copy["details"] = {"description": description}

        # Determine status and reason
        if m_id in active_pool:
            m_copy["status_category"] = "active"
            m_copy["reason"] = "Active in pool"
            # Default preference to 100 if not set but active
            m_copy["preference"] = pref if pref is not None else 100.0
        elif not settings.is_model_enabled(m_id):
            m_copy["status_category"] = "disabled"
            m_copy["reason"] = "Manually disabled in setup"
            m_copy["preference"] = pref if pref is not None else 0.0
        else:
            m_copy["status_category"] = "unavailable"
            m_copy["reason"] = "Failed auto-discovery or initialization"
            m_copy["preference"] = pref if pref is not None else 0.0

        models.append(m_copy)

    # Sort: 1. Active (Pref > 0), 2. Active (Pref == 0/None), 3. Unavailable, 4. Disabled
    def sort_key(m):
        if m["status_category"] == "active":
            # Active and turned on (Pref > 0)
            if (m["preference"] or 0) > 0:
                return (0, -(m["preference"] or 0))
            # Active but "None" (Pref == 0)
            return (1, 0)

        category_order = {"unavailable": 2, "disabled": 3}
        return (category_order.get(m["status_category"], 4), 0)

    models.sort(key=sort_key)

    return {"models": models}


@router.post("/models/preference")
async def update_model_preference_endpoint(req: ModelPreferenceRequest):
    from src.config.settings import update_model_preference
    from src.router.core import router_core

    update_model_preference(req.model_id, req.value)
    router_core.reload()
    return {"status": "success"}


@router.get("/dashboard", response_class=HTMLResponse)
async def get_dashboard():
    """
    Get a simple HTML dashboard for routing metrics
    """
    html_content = """
    <!DOCTYPE html>
    <html>
    <head>
        <title>Reality Router Dashboard</title>
        <style>
            body { font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; margin: 2em; background: radial-gradient(circle at center, #1a234a 0%, #0d1117 100%); background-attachment: fixed; color: #e6edf3; }
            .card { background: rgba(255, 255, 255, 0.05); padding: 20px; border-radius: 12px; border: 1px solid rgba(255, 255, 255, 0.1); backdrop-filter: blur(10px); margin-bottom: 30px; }
            h1 { color: #ffffff; margin-bottom: 0.5em; text-shadow: 0 0 15px rgba(112, 177, 255, 0.5); }
            h2 { color: #bdc3c7; border-bottom: 1px solid rgba(255, 255, 255, 0.1); padding-bottom: 10px; margin-top: 0; }
            .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 20px; }
            .stat { background: rgba(0, 0, 0, 0.2); padding: 15px; border-radius: 8px; border-left: 4px solid #70b1ff; }
            .stat-savings { border-left-color: #1abc9c; background: rgba(26, 188, 156, 0.1); }
            .stat-expense { border-left-color: #70b1ff; background: rgba(112, 177, 255, 0.1); }
            .stat-potential { border-left-color: #70b1ff; background: rgba(112, 177, 255, 0.1); }
            .stat-value { font-size: 1.8em; font-weight: bold; color: #ffffff; margin: 5px 0; }
            .stat-label { color: #8b949e; font-size: 0.85em; text-transform: uppercase; letter-spacing: 1px; }
            table { width: 100%; border-collapse: collapse; margin-top: 15px; }
            th, td { text-align: left; padding: 12px 15px; border-bottom: 1px solid rgba(255, 255, 255, 0.05); }
            th { background: rgba(255, 255, 255, 0.05); color: #8b949e; font-weight: 600; text-transform: uppercase; font-size: 0.75em; }
            tr:last-child td { border-bottom: none; }
            tr:hover { background: rgba(255, 255, 255, 0.03); }
            .badge { padding: 4px 8px; border-radius: 4px; font-size: 0.8em; font-weight: 600; }
            .badge-success { background: rgba(26, 188, 156, 0.2); color: #1abc9c; }
            .boxplot-container { width: 120px; height: 18px; position: relative; margin-top: 6px; background: rgba(255,255,255,0.03); border-radius: 2px; }
            .boxplot-whisker { position: absolute; height: 2px; background: #8b949e; top: 8px; }
            .boxplot-box { position: absolute; height: 10px; background: #70b1ff; top: 4px; opacity: 0.8; }
            .boxplot-median { position: absolute; height: 14px; width: 2px; background: #fff; top: 2px; }
            #pref-slider { -webkit-appearance: none; appearance: none; background: rgba(255,255,255,0.1); border-radius: 5px; outline: none; accent-color: #70b1ff; height: 6px; }
            #pref-slider::-webkit-slider-thumb { -webkit-appearance: none; appearance: none; width: 18px; height: 18px; background: #ffffff; border-radius: 50%; cursor: pointer; box-shadow: 0 0 10px rgba(112, 177, 255, 0.8); }
            #pref-slider::-moz-range-thumb { width: 18px; height: 18px; background: #ffffff; border-radius: 50%; cursor: pointer; box-shadow: 0 0 10px rgba(112, 177, 255, 0.8); }
            .dashboard-row { display: flex; gap: 20px; margin-bottom: 30px; }
            .dashboard-row .card { flex: 1; min-width: 0; margin-bottom: 0; display: flex; flex-direction: column; max-height: 700px; }
            .table-container { overflow: auto; flex-grow: 1; }
            .tabs { display: flex; gap: 10px; margin-bottom: 20px; justify-content: center; }
            .tab-btn { background: rgba(255, 255, 255, 0.1); border: 1px solid rgba(255, 255, 255, 0.2); color: #fff; padding: 10px 20px; border-radius: 8px; cursor: pointer; font-weight: bold; transition: all 0.2s; }
            .tab-btn:hover { background: rgba(255, 255, 255, 0.2); }
            .tab-btn.active { background: #70b1ff; color: #000; border-color: #70b1ff; }
            .tab-content { display: none; }
            .tab-content.active { display: block; }
            .model-slider { -webkit-appearance: none; appearance: none; background: rgba(255,255,255,0.1); border-radius: 5px; outline: none; accent-color: #1abc9c; height: 6px; width: 100px; }
            .model-slider::-webkit-slider-thumb { -webkit-appearance: none; appearance: none; width: 14px; height: 14px; background: #ffffff; border-radius: 50%; cursor: pointer; box-shadow: 0 0 5px rgba(26, 188, 156, 0.8); }

            .tooltip { position: relative; display: inline-block; cursor: help; border-bottom: 1px dotted rgba(255,255,255,0.3); }
            .tooltip .tooltiptext { visibility: hidden; width: 400px; background-color: #1c2a36; color: #fff; text-align: left; border-radius: 10px; padding: 18px; position: absolute; z-index: 1000; top: -10px; left: 105%; opacity: 0; transition: opacity 0.3s; border: 1px solid rgba(255,255,255,0.15); box-shadow: 0 10px 30px rgba(0,0,0,0.6); font-size: 0.95em; pointer-events: auto; white-space: normal; line-height: 1.6; word-wrap: break-word; max-height: 400px; overflow: auto; scrollbar-width: thin; }
            .tooltip:hover .tooltiptext { visibility: visible; opacity: 1; }
            .tooltiptext div { margin-bottom: 4px; display: flex; justify-content: space-between; }
            .tooltiptext b { color: #70b1ff; }

            @media (max-width: 1100px) { .dashboard-row { flex-direction: column; } .dashboard-row .card { max-height: none; } }
        </style>
    </head>
    <body>
        <div style="max-width: 1200px; margin: 0 auto;">
            <div style="text-align: center; margin-bottom: 40px;">
                <h1 style="display: inline-block; margin-bottom: 5px; letter-spacing: 2px;">REALITY ROUTER CONTROL CENTER</h1>
                <div id="version-badge" style="font-size: 0.85em; color: #8b949e; margin-top: 5px;">Version: <span id="current-version">0.0.10</span></div>
                <div id="update-alert" style="display: none; margin-top: 10px; color: #f39c12; font-weight: bold; background: rgba(243, 156, 18, 0.1); padding: 5px 15px; border-radius: 5px; border: 1px solid rgba(243, 156, 18, 0.3);">
                    ⚠️ A new version is available! Run the installer to update.
                </div>
                <div id="api-alert" style="display: none; margin-top: 15px; background: rgba(255, 255, 255, 0.05); padding: 15px 20px; border-radius: 8px; border: 1px solid rgba(255, 255, 255, 0.1); text-align: left; font-size: 0.9em; box-shadow: 0 4px 15px rgba(0,0,0,0.2);">
                    <div id="api-alert-title" style="font-weight: bold; font-size: 1.1em; margin-bottom: 8px; display: flex; align-items: center; gap: 8px;"></div>
                    <ul id="api-alert-list" style="margin: 0; padding-left: 20px; line-height: 1.6; color: #cbd5e1;"></ul>
                    <div id="api-alert-remediation" style="margin-top: 10px; font-size: 0.85em; font-style: italic; color: #8b949e; border-top: 1px solid rgba(255,255,255,0.05); padding-top: 8px;"></div>
                </div>
            </div>

            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 25px; max-width: 1200px;">
                <div class="tabs" style="margin-bottom: 0;">
                    <button class="tab-btn active" onclick="switchTab('performance', event)">Performance</button>
                    <button class="tab-btn" onclick="switchTab('settings', event)">Settings</button>
                </div>
                <div>
                    <select id="time-window" onchange="loadData()" style="background: rgba(255, 255, 255, 0.08); border: 1px solid rgba(255, 255, 255, 0.15); color: #fff; padding: 10px 18px; border-radius: 8px; font-weight: bold; cursor: pointer; outline: none; transition: background 0.2s;">
                        <option value="all">All Time</option>
                        <option value="24h">Last 24 Hours</option>
                        <option value="7d">Last 7 Days</option>
                        <option value="30d">Last 30 Days</option>
                    </select>
                </div>
            </div>

            <div id="tab-performance" class="tab-content active">
                <div id="summary" class="card">
                <h2>System Health & Usage</h2>
                <div class="grid" id="summary-grid">
                    <div class="stat">Loading stats...</div>
                </div>
            </div>

            <div id="models" class="card">
                <h2>Model Performance & Unit Economics</h2>
                <div class="table-container">
                    <table id="models-table">
                        <thead>
                            <tr>
                                <th>Intelligence Provider</th>
                                <th>Calls</th>
                                <th>Positive Feedback</th>
                                <th>Total Cost & Dist</th>
                                <th>Avg Latency & Dist</th>
                                <th>Throughput (Tokens)</th>
                                <th>Avg Utility & Prob Dist</th>
                            </tr>
                        </thead>
                        <tbody id="models-body"></tbody>
                    </table>
                </div>
                <div style="text-align: right; margin-top: 10px; font-size: 0.8em; color: #8b949e;">
                    *Pricing data powered by <a href="https://github.com/BerriAI/litellm" target="_blank" style="color: #70b1ff; text-decoration: none;">LiteLLM</a>
                </div>
            </div>

            <div class="dashboard-row">
                <div id="agents" class="card">
                    <h2>Agent Activity</h2>
                    <div class="table-container">
                        <table>
                            <thead>
                                <tr>
                                    <th>Agent ID</th>
                                    <th>Requests</th>
                                    <th>Total Cost</th>
                                    <th>Total Tokens</th>
                                    <th>Success Rate</th>
                                </tr>
                            </thead>
                            <tbody id="agents-body"></tbody>
                        </table>
                    </div>
                </div>

                <div id="recent-events" class="card">
                    <h2>Recent Events Trace</h2>
                    <div class="table-container" id="events-container">
                        <!-- Events will be injected here -->
                    </div>
                </div>
            </div>
        </div> <!-- End tab-performance -->

        <div id="tab-settings" class="tab-content">
            <div id="strategy-card" class="card">
                <div style="display: flex; justify-content: space-between; align-items: center;">
                    <h2>Routing Strategy (Snap vs. Ladder)</h2>
                    <div id="strategy-badge" style="font-family: monospace; color: #70b1ff; font-weight: bold; font-size: 1.1em; background: rgba(112, 177, 255, 0.1); padding: 4px 12px; border-radius: 20px; border: 1px solid rgba(112, 177, 255, 0.2);">Snap</div>
                </div>
                <div style="display: flex; gap: 15px; margin-top: 18px;">
                    <button id="strategy-snap-btn" onclick="setStrategy('snap')" style="flex: 1; padding: 12px 18px; border-radius: 8px; font-weight: bold; cursor: pointer; border: 1px solid rgba(112, 177, 255, 0.4); background: rgba(112, 177, 255, 0.2); color: #fff; transition: all 0.2s;">
                        ⚡ Snap (Single-shot Utility)
                    </button>
                    <button id="strategy-ladder-btn" onclick="setStrategy('ladder')" style="flex: 1; padding: 12px 18px; border-radius: 8px; font-weight: bold; cursor: pointer; border: 1px solid rgba(255, 255, 255, 0.1); background: rgba(255, 255, 255, 0.05); color: #8b949e; transition: all 0.2s;">
                        🪜 Ladder (Sequential Escalation)
                    </button>
                </div>
                <div style="margin-top: 12px; font-size: 0.88em; color: #8b949e; text-align: center;" id="strategy-desc">
                    Snap routes each request immediately to the model maximizing expected utility.
                </div>
                <div id="strategy-status" style="text-align: center; font-size: 0.85em; color: #70b1ff; margin-top: 8px; height: 1em;"></div>
            </div>

            <div id="preferences" class="card">
                <div style="display: flex; justify-content: space-between; align-items: center;">
                    <h2>Routing Preferences</h2>
                    <div id="ratio-display" style="font-family: monospace; color: #70b1ff; font-weight: bold; font-size: 1.1em; background: rgba(112, 177, 255, 0.1); padding: 4px 12px; border-radius: 20px; border: 1px solid rgba(112, 177, 255, 0.2);">Ratio: 1:1</div>
                </div>
                <div style="display: flex; align-items: center; justify-content: space-between; margin-top: 20px;">
                    <div style="font-weight: bold; color: #e6edf3; width: 140px; text-align: right;">Cost</div>
                    <div style="flex-grow: 1; margin: 0 20px; text-align: center;">
                        <input type="range" id="pref-slider" min="0" max="100" value="50" style="width: 100%; cursor: pointer;">
                        <div style="display: flex; justify-content: space-between; font-size: 0.8em; color: #8b949e; margin-top: 8px;">
                            <span>100:1</span>
                            <span id="reset-btn" style="cursor: pointer; color: #70b1ff; text-decoration: underline;">1:1 (Reset)</span>
                            <span>1:100</span>
                        </div>
                    </div>
                    <div style="font-weight: bold; color: #e6edf3; width: 140px; text-align: left;">Time</div>
                </div>
                <div style="text-align: center; margin-top: 15px; font-size: 0.9em; color: #8b949e; font-style: italic;">
                    Prioritize your objective: lower cost on the left, or faster response on the right.
                </div>
                <div id="pref-status" style="text-align: center; font-size: 0.85em; color: #70b1ff; margin-top: 10px; height: 1em;"></div>
            </div>

            <div class="card">
                <h2>Available Models</h2>
                <div class="table-container">
                    <table>
                        <thead>
                            <tr>
                                <th>Model Name</th>
                                <th>Provider</th>
                                <th>Status</th>
                                <th>Confidence</th>
                            </tr>
                        </thead>
                        <tbody id="all-models-body"></tbody>
                    </table>
                </div>
                <div style="margin-top: 40px; border-top: 1px solid rgba(255,255,255,0.08); padding-top: 25px;">
                    <h3 style="color: #e74c3c; margin-top: 0; display: flex; align-items: center; gap: 8px;">
                        <span>🚨 Danger Zone</span>
                    </h3>
                    <p style="color: #8b949e; font-size: 0.9em; margin-bottom: 20px; line-height: 1.5;">Wiping the database will permanently delete all historical metrics, USD savings, latency logs, and events to zero. Your SSO configurations and API settings will NOT be modified.</p>
                    <button onclick="confirmResetDatabase()" style="background: rgba(231, 76, 60, 0.12); border: 1px solid rgba(231, 76, 60, 0.4); color: #e74c3c; padding: 10px 24px; border-radius: 8px; font-weight: bold; cursor: pointer; transition: all 0.2s; outline: none;" onmouseover="this.style.background='rgba(231, 76, 60, 0.25)'" onmouseout="this.style.background='rgba(231, 76, 60, 0.12)'">
                        Clear Metrics Database
                    </button>
                </div>
            </div> <!-- End tab-settings -->
    </div>

    <script>
        // Tab switching logic
        function switchTab(tabId, event) {
            document.querySelectorAll('.tab-btn').forEach(btn => btn.classList.remove('active'));
            document.querySelectorAll('.tab-content').forEach(content => content.classList.remove('active'));

            if (event) event.target.classList.add('active');
            document.getElementById('tab-' + tabId).classList.add('active');
        }

        // Load and handle preferences
            async function initPreferences() {
                const slider = document.getElementById('pref-slider');
                const statusEl = document.getElementById('pref-status');
                const ratioDisplay = document.getElementById('ratio-display');
                const resetBtn = document.getElementById('reset-btn');

                function updateRatioDisplay(val) {
                    if (val <= 50) {
                        const ratio = 100 - (99 * val / 50.0);
                        ratioDisplay.innerText = `Ratio: ${Math.round(ratio)}:1`;
                    } else {
                        const ratio = 1 + (99 * (val - 50) / 50.0);
                        ratioDisplay.innerText = `Ratio: 1:${Math.round(ratio)}`;
                    }
                }

                try {
                    const res = await fetch('/metrics/preferences');
                    const data = await res.json();
                    if (data && data.value !== undefined) {
                        slider.value = data.value;
                        updateRatioDisplay(data.value);
                    }
                } catch (e) { console.error("Failed to load preferences", e); }

                let timeout = null;

                const savePreferences = async () => {
                    statusEl.innerText = "Saving...";
                    try {
                        const res = await fetch('/metrics/preferences', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ value: parseInt(slider.value) })
                        });
                        if (res.ok) {
                            statusEl.innerText = "Preferences updated successfully!";
                            setTimeout(() => statusEl.innerText = "", 2000);
                        } else {
                            statusEl.innerText = "Failed to update.";
                        }
                    } catch (err) {
                        statusEl.innerText = "Error communicating with server.";
                    }
                };

                slider.addEventListener('input', () => {
                    updateRatioDisplay(slider.value);
                    statusEl.innerText = "Pending update...";
                    clearTimeout(timeout);
                    timeout = setTimeout(savePreferences, 300);
                });

                resetBtn.addEventListener('click', () => {
                    slider.value = 50;
                    updateRatioDisplay(50);
                    savePreferences();
                });
            }
            initPreferences();

            function updateStrategyUI(mode) {
                const isLadder = (mode === 'ladder' || mode === 'tiered_assessment');
                const badge = document.getElementById('strategy-badge');
                const snapBtn = document.getElementById('strategy-snap-btn');
                const ladderBtn = document.getElementById('strategy-ladder-btn');
                const desc = document.getElementById('strategy-desc');

                if (isLadder) {
                    if (badge) badge.innerText = 'Ladder';
                    if (snapBtn) {
                        snapBtn.style.background = 'rgba(255, 255, 255, 0.05)';
                        snapBtn.style.borderColor = 'rgba(255, 255, 255, 0.1)';
                        snapBtn.style.color = '#8b949e';
                    }
                    if (ladderBtn) {
                        ladderBtn.style.background = 'rgba(112, 177, 255, 0.2)';
                        ladderBtn.style.borderColor = 'rgba(112, 177, 255, 0.4)';
                        ladderBtn.style.color = '#fff';
                    }
                    if (desc) desc.innerText = 'Ladder starts with a cheap rung and sequentially escalates if lower rungs underperform.';
                } else {
                    if (badge) badge.innerText = 'Snap';
                    if (snapBtn) {
                        snapBtn.style.background = 'rgba(112, 177, 255, 0.2)';
                        snapBtn.style.borderColor = 'rgba(112, 177, 255, 0.4)';
                        snapBtn.style.color = '#fff';
                    }
                    if (ladderBtn) {
                        ladderBtn.style.background = 'rgba(255, 255, 255, 0.05)';
                        ladderBtn.style.borderColor = 'rgba(255, 255, 255, 0.1)';
                        ladderBtn.style.color = '#8b949e';
                    }
                    if (desc) desc.innerText = 'Snap routes each request immediately to the model maximizing expected utility.';
                }
            }

            async function initStrategy() {
                try {
                    const res = await fetch('/metrics/strategy');
                    if (res.ok) {
                        const data = await res.json();
                        updateStrategyUI(data.mode);
                    }
                } catch (e) {
                    console.error("Failed to load strategy", e);
                }
            }

            async function setStrategy(mode) {
                const statusEl = document.getElementById('strategy-status');
                if (statusEl) statusEl.innerText = "Updating strategy...";
                try {
                    const res = await fetch('/metrics/strategy', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ strategy: mode })
                    });
                    if (res.ok) {
                        updateStrategyUI(mode);
                        if (statusEl) {
                            statusEl.innerText = `Strategy updated to ${mode === 'ladder' ? 'Ladder' : 'Snap'}!`;
                            setTimeout(() => statusEl.innerText = "", 2000);
                        }
                    } else {
                        if (statusEl) statusEl.innerText = "Failed to update strategy.";
                    }
                } catch (e) {
                    console.error("Failed to update strategy", e);
                    if (statusEl) statusEl.innerText = "Error communicating with server.";
                }
            }

            initStrategy();

            async function loadAllModels() {
                try {
                    const res = await fetch('/metrics/models/all');
                    const data = await res.json();

                    const tbody = document.getElementById('all-models-body');
                    tbody.innerHTML = '';

                    if (data.models && data.models.length > 0) {
                        data.models.forEach(m => {
                            const tr = document.createElement('tr');
                            let statusHtml = '';
                            if (m.status_category === 'active') {
                                statusHtml = `<span class="badge badge-success">Active</span>`;
                            } else if (m.status_category === 'disabled') {
                                statusHtml = `<span class="badge" style="background: rgba(231, 76, 60, 0.2); color: #e74c3c;">Disabled</span>`;
                            } else {
                                statusHtml = `<span class="badge" style="background: rgba(243, 156, 18, 0.2); color: #f39c12;" title="${m.reason}">Unavailable</span>`;
                            }

                            let detailsHtml = '';
                            if (m.details) {
                                detailsHtml = `
                                    <div class="tooltiptext">
                                        <div style="margin-bottom: 12px; color: #e6edf3; line-height: 1.5; border-bottom: 1px solid rgba(255,255,255,0.1); padding-bottom: 10px;">${m.details.description}</div>
                                        ${m.details.prompt_cost ? `
                                        <div style="margin-top: 8px;"><b>In Cost:</b> <span>${m.details.prompt_cost}</span></div>
                                        <div><b>Out Cost:</b> <span>${m.details.completion_cost}</span></div>
                                        <div><b>Max Tokens:</b> <span>${m.details.max_tokens}</span></div>
                                        <div><b>Tools:</b> <span>${m.details.supports_tools}</span></div>
                                        <div><b>Logprobs:</b> <span>${m.details.supports_logprobs}</span></div>
                                        ` : ''}
                                    </div>
                                `;
                            }

                            tr.innerHTML = `
                                <td>
                                    <div class="${m.details ? 'tooltip' : ''}">
                                        <strong>${m.name}</strong>
                                        ${detailsHtml}
                                    </div>
                                    <br>
                                    <small style="color:#8b949e;">${m.id}</small>
                                    ${m.status_category === 'unavailable' ? `<br><small style="color:#f39c12; font-style: italic;">${m.reason}</small>` : ''}
                                </td>
                                <td><span class="badge" style="background: rgba(255,255,255,0.1); color: #ccc;">${m.provider}</span></td>
                                <td>${statusHtml}</td>
                                <td>
                                    <div style="display: flex; align-items: center; gap: 8px;">
                                        <small style="color: #e74c3c;">None</small>
                                        <input type="range" class="model-slider" min="0" max="100" value="${m.preference !== undefined ? m.preference : 0}" onchange="updateModelPreference('${m.id}', this.value)" title="Confidence: ${m.preference !== undefined ? m.preference : 0}%">
                                        <small style="color: #1abc9c;">High</small>
                                    </div>
                                </td>
                            `;
                            tbody.appendChild(tr);
                        });
                    } else {
                        tbody.innerHTML = '<tr><td colspan="4" style="text-align: center; color: #8b949e;">No models configured...</td></tr>';
                    }
                } catch (e) {
                    console.error("Failed to load models list", e);
                }
            }

            async function updateModelPreference(modelId, value) {
                try {
                    const res = await fetch('/metrics/models/preference', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ model_id: modelId, value: parseFloat(value) })
                    });
                    if (res.ok) {
                        loadAllModels();
                    }
                } catch (e) {
                    console.error("Failed to update model preference", e);
                }
            }

            async function confirmResetDatabase() {
                const confirmed = window.confirm("⚠️ DANGER: Are you absolutely sure you want to delete all historical logs, USD savings, and latency metrics? This action is permanent and cannot be undone.");
                if (confirmed) {
                    try {
                        const res = await fetch('/metrics/reset', { method: 'POST' });
                        if (res.ok) {
                            alert("✅ Database cleared successfully!");
                            location.reload();
                        } else {
                            alert("❌ Failed to clear database.");
                        }
                    } catch (e) {
                        alert("❌ Error connecting to server.");
                    }
                }
            }

            loadAllModels();

            async function checkVersion() {
                try {
                    const response = await fetch('https://api.github.com/repos/Lars-confi/RealityRouter/tags');
                    const tags = await response.json();
                    if (tags && tags.length > 0) {
                        // Strip 'v' prefix if it exists (e.g. 'v0.0.1' -> '0.0.1')
                        const latestVersion = tags[0].name.replace(/^v/, '');
                        const currentVersion = document.getElementById('current-version').innerText.replace(/^v/, '');

                        function isNewer(latest, current) {
                            const latestParts = latest.split('.').map(Number);
                            const currentParts = current.split('.').map(Number);
                            const maxLen = Math.max(latestParts.length, currentParts.length);
                            for (let i = 0; i < maxLen; i++) {
                                const l = latestParts[i] || 0;
                                const c = currentParts[i] || 0;
                                if (l > c) return true;
                                if (l < c) return false;
                            }
                            return false;
                        }

                        if (isNewer(latestVersion, currentVersion)) {
                            const alertEl = document.getElementById('update-alert');
                            alertEl.style.display = 'inline-block';
                            alertEl.innerHTML = `⚠️ Version ${latestVersion} is available! Run the installer to update.`;
                        }
                    }
                } catch (error) {
                    console.error('Error checking for updates:', error);
                }
            }
            checkVersion();

            async function loadData() {
                try {
                    const windowVal = document.getElementById('time-window').value;
                    const res = await fetch('/metrics/summary?window=' + windowVal);
                    const data = await res.json();
                    
                    // Update API Key/Billing Alerts
                    const apiAlertEl = document.getElementById('api-alert');
                    const apiAlertTitle = document.getElementById('api-alert-title');
                    const apiAlertList = document.getElementById('api-alert-list');
                    const apiAlertRemediation = document.getElementById('api-alert-remediation');
                    if (data.api_key_alerts && data.api_key_alerts.length > 0) {
                        apiAlertEl.style.display = 'block';
                        apiAlertList.innerHTML = '';
                        
                        // We classify based on the first alert's category to determine style
                        const mainAlert = data.api_key_alerts[0];
                        const category = mainAlert.category || 'generic';
                        
                        if (category === 'credentials') {
                            apiAlertEl.style.borderColor = 'rgba(231, 76, 60, 0.25)';
                            apiAlertEl.style.background = 'rgba(231, 76, 60, 0.08)';
                            apiAlertTitle.style.color = '#e74c3c';
                            apiAlertTitle.innerHTML = '🚨 WARNING: API Key, Authentication, or Billing Failures Detected!';
                            apiAlertRemediation.innerHTML = "💡 <b>Action Required:</b> Open your terminal and run <code>python3 start_router.py</code> to refresh your provider credentials or update your provider's billing account.";
                        } else if (category === 'token_limit') {
                            apiAlertEl.style.borderColor = 'rgba(243, 156, 18, 0.25)';
                            apiAlertEl.style.background = 'rgba(243, 156, 18, 0.08)';
                            apiAlertTitle.style.color = '#f39c12';
                            apiAlertTitle.innerHTML = '⚠️ WARNING: Model Output/Context Limit Exceeded!';
                            apiAlertRemediation.innerHTML = "💡 <b>Notice:</b> Your caller sent a <code>max_tokens</code> or prompt size exceeding this model's cap. Reality Router clamps these automatically (so requests still proceed), but you can also reduce the value client-side in your agent settings.";
                        } else if (category === 'rate_limit') {
                            apiAlertEl.style.borderColor = 'rgba(52, 152, 219, 0.25)';
                            apiAlertEl.style.background = 'rgba(52, 152, 219, 0.08)';
                            apiAlertTitle.style.color = '#3498db';
                            apiAlertTitle.innerHTML = '⏳ WARNING: Upstream Rate Limits Exceeded (429)!';
                            apiAlertRemediation.innerHTML = "💡 <b>Notice:</b> This model is hitting temporary rate limits. Reality Router's circuit breaker will temporarily trip and failover, but you should consider upgrading your provider tier if this happens frequently.";
                        } else {
                            apiAlertEl.style.borderColor = 'rgba(255, 255, 255, 0.15)';
                            apiAlertEl.style.background = 'rgba(255, 255, 255, 0.05)';
                            apiAlertTitle.style.color = '#e6edf3';
                            apiAlertTitle.innerHTML = '⚠️ WARNING: Active Model Failures Detected!';
                            apiAlertRemediation.innerHTML = "💡 <b>Action Required:</b> Check the raw error messages below to diagnose why this model connection failed.";
                        }
                        
                        data.api_key_alerts.forEach(alert => {
                            const li = document.createElement('li');
                            li.innerHTML = `Model <b>${alert.model_name}</b> failed at ${alert.timestamp}. Error: <code style="color: #ff8b8b; font-family: monospace;">${alert.error_message}</code>`;
                            apiAlertList.appendChild(li);
                        });
                    } else {
                        apiAlertEl.style.display = 'none';
                    }
 
                    // Update Summary Grid
                    const summaryGrid = document.getElementById('summary-grid');
                    const savings = Math.max(0, data.potential_max_cost - data.total_cost);

                    let bestProbModel = "N/A";
                    let bestProbVal = -1;
                    let bestCostModel = "N/A";
                    let bestCostVal = Infinity;
                    let bestTimeModel = "N/A";
                    let bestTimeVal = Infinity;

                    let leastProbModel = "N/A";
                    let leastProbVal = Infinity;
                    let chattiestModel = "N/A";
                    let chattiestVal = -1;
                    let shyestModel = "N/A";
                    let shyestVal = Infinity;
                    let confusedModel = "N/A";
                    let confusedVal = -1;

                    for (const [id, stats] of Object.entries(data.models)) {
                        if (stats.requests === 0) continue;
                        let name = stats.name || id;

                        if (stats.prob_stats && stats.prob_stats.median > bestProbVal) {
                            bestProbVal = stats.prob_stats.median;
                            bestProbModel = name;
                        }
                        if (stats.prob_stats && stats.prob_stats.median < leastProbVal) {
                            leastProbVal = stats.prob_stats.median;
                            leastProbModel = name;
                        }
                        if (stats.cost_stats && stats.cost_stats.median < bestCostVal) {
                            bestCostVal = stats.cost_stats.median;
                            bestCostModel = name;
                        }
                        if (stats.time_stats && stats.time_stats.median < bestTimeVal) {
                            bestTimeVal = stats.time_stats.median;
                            bestTimeModel = name;
                        }

                        let avgTokens = stats.total_completion_tokens / stats.requests;
                        if (avgTokens > chattiestVal) {
                            chattiestVal = avgTokens;
                            chattiestModel = name;
                        }
                        if (avgTokens < shyestVal) {
                            shyestVal = avgTokens;
                            shyestModel = name;
                        }

                        let errorRate = 1.0 - (stats.success_count / stats.requests);
                        if (errorRate > confusedVal) {
                            confusedVal = errorRate;
                            confusedModel = name;
                        }
                    }
                    if (bestCostVal === Infinity) bestCostVal = 0;
                    if (bestTimeVal === Infinity) bestTimeVal = 0;
                    if (bestProbVal === -1) bestProbVal = 0;
                    if (leastProbVal === Infinity) leastProbVal = 0;
                    if (chattiestVal === -1) chattiestVal = 0;
                    if (shyestVal === Infinity) shyestVal = 0;
                    if (confusedVal === -1) confusedVal = 0;

                    summaryGrid.innerHTML = `
                        <div class="stat"><div class="stat-label">Total Volume</div><div class="stat-value">${data.total_requests.toLocaleString()}</div><div class="stat-label">Requests</div></div>
                        <div class="stat stat-expense"><div class="stat-label">Accrued Expense</div><div class="stat-value">$${data.total_cost.toFixed(2)}</div><div class="stat-label">Actual USD</div></div>
                        <div class="stat stat-potential"><div class="stat-label">Potential Cost</div><div class="stat-value">$${data.potential_max_cost.toFixed(2)}</div><div class="stat-label">Max Model USD</div></div>
                        <div class="stat stat-savings"><div class="stat-label">Total Savings</div><div class="stat-value">$${savings.toFixed(2)}</div><div class="stat-label">Retained Value</div></div>
                        <div class="stat"><div class="stat-label">Success Density</div><div class="stat-value">${(data.success_rate * 100).toFixed(1)}%</div><div class="stat-label">Operational</div></div>
                        <div class="stat" style="border-left-color: #70b1ff; background: rgba(112, 177, 255, 0.05);"><div class="stat-label">Most Reliable</div><div class="stat-value" style="font-size: 1.2em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #ffffff;" title="${bestProbModel}">${bestProbModel}</div><div class="stat-label" style="color: #8b949e;">${bestProbVal.toFixed(2)} (Med Prob)</div></div>
                        <div class="stat" style="border-left-color: #70b1ff; background: rgba(112, 177, 255, 0.05);"><div class="stat-label">Most Economical</div><div class="stat-value" style="font-size: 1.2em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #ffffff;" title="${bestCostModel}">${bestCostModel}</div><div class="stat-label" style="color: #8b949e;">$${bestCostVal.toFixed(2)} (Med Cost)</div></div>
                        <div class="stat" style="border-left-color: #70b1ff; background: rgba(112, 177, 255, 0.05);"><div class="stat-label">Fastest Response</div><div class="stat-value" style="font-size: 1.2em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #ffffff;" title="${bestTimeModel}">${bestTimeModel}</div><div class="stat-label" style="color: #8b949e;">${bestTimeVal.toFixed(2)}s (Med Time)</div></div>
                        <div class="stat" style="border-left-color: #8b949e; background: rgba(139, 148, 158, 0.05);"><div class="stat-label">Least Reliable</div><div class="stat-value" style="font-size: 1.2em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #ffffff;" title="${leastProbModel}">${leastProbModel}</div><div class="stat-label" style="color: #8b949e;">${leastProbVal.toFixed(2)} (Med Prob)</div></div>
                        <div class="stat" style="border-left-color: #70b1ff; background: rgba(112, 177, 255, 0.05);"><div class="stat-label">Chattiest</div><div class="stat-value" style="font-size: 1.2em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #ffffff;" title="${chattiestModel}">${chattiestModel}</div><div class="stat-label" style="color: #8b949e;">${chattiestVal.toFixed(0)} (Avg Tokens)</div></div>
                        <div class="stat" style="border-left-color: #70b1ff; background: rgba(112, 177, 255, 0.05);"><div class="stat-label">Most Shy</div><div class="stat-value" style="font-size: 1.2em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #ffffff;" title="${shyestModel}">${shyestModel}</div><div class="stat-label" style="color: #8b949e;">${shyestVal.toFixed(0)} (Avg Tokens)</div></div>
                        <div class="stat" style="border-left-color: #70b1ff; background: rgba(112, 177, 255, 0.05);"><div class="stat-label">Clumsiest Model</div><div class="stat-value" style="font-size: 1.2em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #ffffff;" title="${confusedModel}">${confusedModel}</div><div class="stat-label" style="color: #8b949e;">${(confusedVal * 100).toFixed(1)}% (Error Rate)</div></div>
                    `;

                    // Update Agents Table
                    const agentsBody = document.getElementById('agents-body');
                    agentsBody.innerHTML = '';
                    const sortedAgents = Object.entries(data.agents).sort((a, b) => b[1].requests - a[1].requests);
                    for (const [id, stats] of sortedAgents) {
                        const row = document.createElement('tr');
                        const rate = ((stats.success_count / stats.requests) * 100).toFixed(1);
                        row.innerHTML = `
                            <td style="font-weight: 600;">${id}</td>
                            <td>${stats.requests.toLocaleString()}</td>
                            <td>$${stats.total_cost.toFixed(2)}</td>
                            <td>${stats.total_tokens.toLocaleString()}</td>
                            <td><span class="badge ${rate > 90 ? 'badge-success' : ''}">${rate}%</span></td>
                        `;
                        agentsBody.appendChild(row);
                    }

                    // Update Models Table
                    const modelsBody = document.getElementById('models-body');
                    modelsBody.innerHTML = '';

                    const sortedModels = Object.entries(data.models).sort((a, b) => b[1].requests - a[1].requests);

                    let maxCost = 0;
                    let maxTime = 0;
                    for (const [id, stats] of sortedModels) {
                        if (stats.cost_stats && stats.cost_stats.max > maxCost) maxCost = stats.cost_stats.max;
                        if (stats.time_stats && stats.time_stats.max > maxTime) maxTime = stats.time_stats.max;
                    }
                    if (maxCost === 0) maxCost = 1;
                    if (maxTime === 0) maxTime = 1;

                    function makeBoxplot(stats, globalMax, isProb) {
                        if (!stats) return '';
                        let min = stats.min, q1 = stats.q1, med = stats.median, q3 = stats.q3, max = stats.max;
                        let p10 = stats.p10 !== undefined ? stats.p10 : min;
                        let p90 = stats.p90 !== undefined ? stats.p90 : max;
                        let scale = globalMax;
                        if (isProb) { scale = 1.0; }

                        let pMin = (min / scale) * 100;
                        let pQ1 = (q1 / scale) * 100;
                        let pMed = (med / scale) * 100;
                        let pQ3 = (q3 / scale) * 100;
                        let pMax = (max / scale) * 100;

                        return `
                        <div class="boxplot-container" title="Min (0%): ${min.toFixed(2)}&#10;10th Percentile: ${p10.toFixed(2)}&#10;25th Percentile (Q1): ${q1.toFixed(2)}&#10;Median (50%): ${med.toFixed(2)}&#10;75th Percentile (Q3): ${q3.toFixed(2)}&#10;90th Percentile: ${p90.toFixed(2)}&#10;Max (100%): ${max.toFixed(2)}">
                            <div class="boxplot-whisker" style="left: ${pMin}%; width: ${pMax - pMin}%; background: #8b949e;"></div>
                            <div class="boxplot-box" style="left: ${pQ1}%; width: ${Math.max(0.5, pQ3 - pQ1)}%; background: #70b1ff;"></div>
                            <div class="boxplot-median" style="left: ${pMed}%;"></div>
                        </div>`;
                    }

                    for (const [id, stats] of sortedModels) {
                        const row = document.createElement('tr');
                        const avgUtil = stats.requests ? (stats.total_utility / stats.requests) : 0;
                        row.innerHTML = `
                            <td>
                                <div style="font-weight: 600; color: #ffffff;">${stats.name || id}</div>
                                <div style="font-size: 0.75em; color: #8b949e;">${id}</div>
                            </td>
                            <td>${stats.requests.toLocaleString()}</td>
                            <td>
                                <div style="font-weight: 600; color: ${stats.feedback_count > 0 && stats.positive_feedback_count / stats.feedback_count >= 0.5 ? '#1abc9c' : (stats.feedback_count > 0 ? '#e74c3c' : '#8b949e')};">
                                    ${stats.feedback_count ? Math.round((stats.positive_feedback_count / stats.feedback_count) * 100) + '%' : 'N/A'}
                                </div>
                                <div style="font-size: 0.75em; color: #8b949e;">${stats.positive_feedback_count} / ${stats.feedback_count}</div>
                            </td>
                            <td>
                                <div>$${stats.total_cost.toFixed(2)}</div>
                                ${makeBoxplot(stats.cost_stats, maxCost, false)}
                            </td>
                            <td>
                                <div>${stats.total_time ? (stats.total_time / stats.requests).toFixed(2) + 's' : 'N/A'}</div>
                                ${makeBoxplot(stats.time_stats, maxTime, false)}
                            </td>
                            <td>
                                <div style="font-size: 0.85em;">P: ${stats.total_prompt_tokens.toLocaleString()}</div>
                                <div style="font-size: 0.85em;">C: ${stats.total_completion_tokens.toLocaleString()}</div>
                            </td>
                            <td>
                                <div style="margin-bottom: 4px;"><span class="badge badge-success">${avgUtil.toFixed(2)}</span></div>
                                ${makeBoxplot(stats.prob_stats, 1.0, true)}
                            </td>
                        `;
                        modelsBody.appendChild(row);
                    }

                    // Update Recent Events
                    const eventsContainer = document.getElementById('events-container');
                    eventsContainer.innerHTML = '';

                    if (data.recent_events && data.recent_events.length > 0) {
                        for (const event of data.recent_events) {
                            const eventDiv = document.createElement('div');
                            eventDiv.style.marginBottom = '30px';
                            eventDiv.style.padding = '20px';
                            eventDiv.style.border = '1px solid rgba(255, 255, 255, 0.1)';
                            eventDiv.style.borderRadius = '8px';
                            eventDiv.style.background = 'rgba(255, 255, 255, 0.05)';
                            eventDiv.style.backdropFilter = 'blur(10px)';
                            eventDiv.style.fontFamily = "'Courier New', Courier, monospace";

                            let html = `
                                <div style="color: rgba(255,255,255,0.2); text-align: center; margin-bottom: 4px;">=====================================================</div>
                                <div style="color: #ffffff; text-align: center; font-weight: bold; margin-bottom: 4px; letter-spacing: 2px; text-shadow: 0 0 10px rgba(112, 177, 255, 0.5);">Event Detail View</div>
                                <div style="color: rgba(255,255,255,0.2); text-align: center; margin-bottom: 12px;">=====================================================</div>

                                <div style="font-size: 0.9em; line-height: 1.4; margin-bottom: 20px; color: #ccc;">
                                    <strong>Timestamp:</strong> ${event.timestamp}<br>
                                    <strong>Status:</strong>    <span style="color: ${event.success ? '#1abc9c' : '#e74c3c'};">${event.success ? '✅ SUCCESS' : '❌ FAILED'}</span><br>
                                    <strong>Agent:</strong>     ${event.agent_id}<br>
                                    <strong>Model:</strong>     ${event.model_name} (${event.model_id})<br>
                                    <strong>Metrics:</strong>   Time: ${event.time.toFixed(2)}s | Cost: $${event.cost.toFixed(6)} | Utility: ${event.expected_utility.toFixed(4)}<br>
                                    <strong>Tokens:</strong>    ${event.prompt_tokens} prompt + ${event.completion_tokens} completion = ${event.total_tokens} total
                                </div>

                                <div style="color: #70b1ff; font-weight: bold; margin-bottom: 8px;">[MODEL COMPARISON]</div>
                                <table style="font-size: 0.85em; width: 100%; border-collapse: collapse;">
                                    <thead>
                                        <tr style="border-bottom: 1px solid rgba(255,255,255,0.1); color: #8b949e;">
                                            <th style="text-align: left; padding: 4px;">Model Name</th>
                                            <th style="text-align: right; padding: 4px;">Utility</th>
                                            <th style="text-align: right; padding: 4px;">Prob</th>
                                            <th style="text-align: right; padding: 4px;">Cost</th>
                                            <th style="text-align: right; padding: 4px;">Time</th>
                                            <th style="text-align: right; padding: 4px;">Uncert</th>
                                            <th style="text-align: center; padding: 4px;">FB</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                            `;

                            if (event.routing_context && event.routing_context.length > 0) {
                                for (const d of event.routing_context) {
                                    const isSelected = d.model_id === event.model_id;
                                    html += `
                                        <tr style="${isSelected ? 'color: #fff; font-weight: bold;' : 'color: #777;'}">
                                            <td style="padding: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 140px;">
                                                ${isSelected ? '>> ' : '   '}${d.name || d.model_id}
                                            </td>
                                            <td style="padding: 4px; text-align: right;">${d.expected_utility.toFixed(4)}</td>
                                            <td style="padding: 4px; text-align: right;">${d.probability.toFixed(2)}</td>
                                            <td style="padding: 4px; text-align: right;">$${(d.cost || 0).toFixed(4)}</td>
                                            <td style="padding: 4px; text-align: right;">${(d.time || 0).toFixed(1)}s</td>
                                            <td style="padding: 4px; text-align: right;">${(d.uncertainty || 0).toFixed(2)}</td>
                                            <td style="padding: 4px; text-align: center;">${d.feedback_required ? '💡' : ''}</td>
                                        </tr>
                                    `;
                                }
                            } else {
                                html += '<tr><td colspan="7" style="text-align: center; color: #555; padding: 10px;">(No pool context available)</td></tr>';
                            }

                            html += `
                                    </tbody>
                                </table>
                                <div style="color: rgba(255,255,255,0.1); margin-top: 10px;">----------------------------------------------------------------------</div>
                            `;
                            eventDiv.innerHTML = html;
                            eventsContainer.appendChild(eventDiv);
                        }
                    } else {
                        eventsContainer.innerHTML = '<div style="padding: 20px; text-align: center; color: #8b949e;">No events recorded in this session...</div>';
                    }
                } catch (e) {
                    console.error("Dashboard sync failed", e);
                }
            }
            loadData();
            setInterval(loadData, 5000);
        </script>
    </body>
    </html>
    """
    return HTMLResponse(content=html_content)
