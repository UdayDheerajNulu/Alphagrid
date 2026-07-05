import json

from agents.base import BaseTradingAgent, AgentDecision
from database.supply_chain import StructuredSupplyChainDB

class SupplyChainImpactAgent(BaseTradingAgent):
    """Reports which theme(s) a cycle's catalyst text matches and their beneficiaries
    (winners) / vulnerable names (losers). Deterministic — no LLM call: the actual
    trading decision for theme names is made by the price-action layer
    (core.indicators.confirm_and_rank), which always-watches the full theme universe
    every cycle (main.py). This agent exists for the dashboard's "what theme fired and
    why" narration, not as a separate trading gate.
    """
    def __init__(self):
        super().__init__(
            name="SupplyChainImpactAgent",
            role="Identifies and isolates downstream parts suppliers impacted by upstream policy structural adjustments."
        )
        self.db_client = StructuredSupplyChainDB()

    def process_catalyst_map(self, narrative_context: str) -> AgentDecision:
        db_insights = self.db_client.query_impacted_assets(narrative_context)
        try:
            node = json.loads(db_insights)
        except Exception:  # noqa: BLE001
            node = {}
        beneficiaries = node.get("beneficiary_tickers", [])
        vulnerable = node.get("vulnerable_tickers", [])

        if beneficiaries or vulnerable:
            action = "BUY" if beneficiaries else "SELL"
            reasoning = (f"Theme matched — beneficiaries (LONG): {beneficiaries or 'none'}; "
                         f"vulnerable (SHORT): {vulnerable or 'none'}.")
        else:
            action = "HOLD"
            reasoning = "No tracked theme matched this cycle's catalyst text."

        return AgentDecision(
            agent_name=self.name,
            action=action,
            target_symbols=beneficiaries or vulnerable,
            confidence_score=0.5 if (beneficiaries or vulnerable) else 0.0,
            reasoning=reasoning,
            catalyst_type="THEMATIC" if (beneficiaries or vulnerable) else "STANDARD",
        )

    # Alias kept so the orchestrator can call either name.
    def analyze_catalyst(self, narrative_context: str) -> AgentDecision:
        return self.process_catalyst_map(narrative_context)