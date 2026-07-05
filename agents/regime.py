from agents.base import BaseTradingAgent, AgentDecision
from core.state import market_state

class RegimeClassifierAgent(BaseTradingAgent):
    def __init__(self):
        super().__init__(
            name="RegimeClassifierAgent",
            role="Classifies broader market environment to gate downstream signals."
        )

    def detect_regime(self) -> str:
        """
        Determines the market state based on Volatility (VIX) and momentum.
        Returns: 'BULL', 'BEAR', 'SIDEWAYS', or 'HIGH_VOL'
        """
        current_vix = market_state.india_vix

        # High volatility trumps all directional trends
        if current_vix > 20.0:
            return "HIGH_VOL"
            
        # In a fully fleshed system, this would evaluate the Nifty 50 SMA (Simple Moving Average)
        # For our local engine, we establish a deterministic baseline
        # Let's assume VIX < 13 is complacent/bullish, 13-16 is sideways, >16 is bearish/choppy
        if current_vix < 13.0:
            return "BULL"
        elif 13.0 <= current_vix <= 16.0:
            return "SIDEWAYS"
        else:
            return "BEAR"