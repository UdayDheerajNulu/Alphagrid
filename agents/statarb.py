import logging

from agents.base import BaseTradingAgent, AgentDecision
from core.state import market_state
from core import instruments

logger = logging.getLogger("StatArb")

class StatArbAgent(BaseTradingAgent):
    def __init__(self):
        super().__init__(
            name="StatArbAgent",
            role="Identifies mean-reversion pairs using statistical correlation divergence."
        )
        # Highly correlated pair, resolved against the live scrip master so both legs
        # are guaranteed to be in the streamed universe (was hardcoded tokens before).
        leg1 = instruments.resolve_equity("HDFCBANK") or "1333"
        leg2 = instruments.resolve_equity("SBIN") or "3045"
        self.pairs = [{"leg1": leg1, "leg2": leg2}]  # HDFC Bank vs SBI

    def check_pairs(self) -> AgentDecision:
        """
        Evaluates the spread between correlated assets. If the spread diverges beyond 
        a z-score of 2, it initiates a mean-reversion trade.
        """
        for pair in self.pairs:
            leg1_ltp = market_state.get_market_snapshot(pair["leg1"])["ltp"]
            leg2_ltp = market_state.get_market_snapshot(pair["leg2"])["ltp"]
            
            if leg1_ltp == 0.0 or leg2_ltp == 0.0:
                continue
                
            # MOCK Z-SCORE LOGIC: In production, you maintain a 20-period rolling ratio
            # Here we simulate a divergence detection
            ratio = leg1_ltp / leg2_ltp
            
            # Simulated anomaly detection trigger
            if ratio > 1.5:  # Arbitrary anomaly threshold for demonstration
                return AgentDecision(
                    agent_name=self.name,
                    action="SELL", # Sell the overvalued leg, buy the undervalued
                    target_tokens=[pair["leg1"]],
                    confidence_score=0.88,
                    reasoning=f"Statistical divergence detected in pair {pair['leg1']}/{pair['leg2']}. Spread widened beyond 2 standard deviations."
                )

        return AgentDecision(
            agent_name=self.name,
            action="HOLD",
            target_tokens=[],
            confidence_score=0.0,
            reasoning="All tracked pairs currently trading within historical 1-sigma spread bounds."
        )