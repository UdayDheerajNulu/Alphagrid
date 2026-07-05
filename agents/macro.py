from agents.base import BaseTradingAgent, AgentDecision
from core.state import market_state
from config import settings

class MacroRiskAgent(BaseTradingAgent):
    def __init__(self):
        super().__init__(
            name="MacroRiskAgent",
            role="Monitors absolute volatility limits. Triggers defensive termination protocols if limits are breached."
        )

    def monitor_black_swan(self) -> AgentDecision:
        # Pull latest metric out of local RAM structure (thread-safe property)
        current_vix = market_state.india_vix
        
        if current_vix >= settings.INDIA_VIX_THRESHOLD:
            return AgentDecision(
                agent_name=self.name,
                action="HALT_ALL",
                target_tokens=[],
                confidence_score=1.0,
                reasoning=f"India VIX at extreme limit: {current_vix}. Initiating structural portfolio safe preservation."
            )
            
        return AgentDecision(
            agent_name=self.name,
            action="HOLD",
            target_tokens=[],
            confidence_score=0.95,
            reasoning=f"System metrics normal. Volatility index at standard range ({current_vix})."
        )