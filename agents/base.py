import os
import json

# --- CRITICAL PROXY BYPASS FOR LOCAL LLM ---
# Prevents Ollama requests from getting hijacked by the Angel One AWS proxy
os.environ['NO_PROXY'] = '127.0.0.1,localhost'
os.environ['no_proxy'] = '127.0.0.1,localhost'

import ollama
from pydantic import BaseModel, Field
from typing import List, Type
from config import settings

class AgentDecision(BaseModel):
    agent_name: str
    action: str = Field(description="BUY, SELL, HOLD, or HALT_ALL")
    # Preferred output: NSE trading symbols (e.g. "BEL", "RELIANCE"). The orchestrator
    # resolves these to feed tokens deterministically and intersects them with the live
    # streamed universe, so the LLM never has to know (or invent) numeric broker tokens.
    target_symbols: List[str] = Field(default=[], description="List of affected NSE trading symbols, e.g. ['BEL','HAL']")
    target_tokens: List[str] = Field(default=[], description="Resolved broker feed tokens (filled in code, not by the LLM)")
    confidence_score: float = Field(default=0.0, description="Deterministic analysis confidence from 0.0 to 1.0")
    reasoning: str = Field(default="", description="Brief structured execution rationale")
    # Extended fields (used by the sentiment pipeline; default-safe for all agents)
    catalyst_type: str = Field(default="STANDARD", description="GEOPOLITICS, RBI_POLICY, EARNINGS, THEMATIC, or STANDARD")
    extracted_theme: str = Field(default="", description="New structural theme if detected")

class BaseTradingAgent:
    def __init__(self, name: str, role: str):
        self.name = name
        self.role = role
        self.model = settings.LOCAL_LLM_MODEL
        self.last_raw_response = ""   # raw text the LLM returned on the last inference

    def run_inference(self, payload: str, structural_tools: list = None) -> AgentDecision:
        # Explicitly dump the expected schema so the LLM knows the exact keys
        schema_expected = json.dumps(AgentDecision.model_json_schema())
        
        system_instructions = (
            f"You are the {self.name}. Role: {self.role}. "
            f"Evaluate the instruction framework. You MUST return your final decision "
            f"formatted EXACTLY as valid JSON complying with this schema: {schema_expected}. "
            f"Do NOT nest the JSON inside other parent keys. Output ONLY the raw JSON object."
        )
        
        try:
            response = ollama.chat(
                model=self.model,
                messages=[
                    {'role': 'system', 'content': system_instructions},
                    {'role': 'user', 'content': payload}
                ],
                tools=structural_tools
            )
            
            # Tool Handling Loop
            if response.message.tool_calls:
                # Multi-agent systems use this execution tree block to parse functional feedback
                for call in response.message.tool_calls:
                    # Dynamic matching logic routing to target functions
                    pass 
                    
            raw_content = response.message.content.strip()
            self.last_raw_response = raw_content

            # Clean markdown blocks if Mistral wraps the JSON
            if raw_content.startswith("```json"):
                raw_content = raw_content[7:-3].strip()
            elif raw_content.startswith("```"):
                raw_content = raw_content[3:-3].strip()
            
            parsed_content = json.loads(raw_content)
            
            # Auto-correction: if Mistral nested the response under a parent key
            if "action" not in parsed_content and len(parsed_content) == 1:
                first_key = list(parsed_content.keys())[0]
                if isinstance(parsed_content[first_key], dict):
                    parsed_content = parsed_content[first_key]
                    
            # Auto-correction: forcefully inject agent name if omitted
            if "agent_name" not in parsed_content:
                parsed_content["agent_name"] = self.name
                
            return AgentDecision(**parsed_content)
            
        except Exception as e:
            # Fallback strategy ensuring continuity during parsing glitches or local LLM drops
            self.last_raw_response = f"[error] {e}"
            print(f"[{self.name}] Inference/Parsing Error: {e}")
            return AgentDecision(
                agent_name=self.name,
                action="HOLD",
                target_tokens=[],
                confidence_score=0.0,
                reasoning=f"Fallback loop initiated due to output parsing variance. Error: {e}"
            )