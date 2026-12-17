"""Portfolio Manager: synthesises the risk-analyst debate into the final decision.

Uses LangChain's ``with_structured_output`` so the LLM produces a typed
``PortfolioDecision`` directly, in a single call. Its rating is the run's
``final_rating``, and the decision is rendered to markdown as
``final_trade_decision`` for the memory log, CLI display and saved reports.
When a provider does not expose structured output, the agent falls back to
free-text generation and the rating is read from that text.
"""

from __future__ import annotations

from tradingagents import horizon as horizon_mod
from tradingagents.agents.context import (
    get_data_integrity_instruction,
    get_horizon_instruction_from_state,
    get_instrument_context_from_state,
    get_language_instruction,
    get_portfolio_context_from_state,
)
from tradingagents.agents.rating import parse_rating
from tradingagents.agents.schemas import PortfolioDecision, render_pm_decision
from tradingagents.agents.structured import NO_EXTERNAL_TOOLS, bind_structured, invoke_structured


def create_portfolio_manager(llm, screening_verification: bool = False):
    structured_llm = bind_structured(llm, PortfolioDecision, "Portfolio Manager")

    def portfolio_manager_node(state) -> dict:
        instrument_context = get_instrument_context_from_state(state)
        portfolio_context = get_portfolio_context_from_state(state)

        history = "" if screening_verification else state["risk_debate_state"]["history"]
        risk_debate_state = state["risk_debate_state"]
        research_plan = state["investment_plan"]
        trader_plan = state["trader_investment_plan"]

        past_context = state.get("past_context", "")
        lessons_line = (
            f"- Lessons from prior decisions and outcomes:\n{past_context}\n"
            if past_context
            else ""
        )
        # 同一 session 的重跑（2026-11-11）：数据没变，结论却翻向，等于让读者
        # 无法相信任何一次输出。把上一轮的评级摆到台面上，翻向必须交代新证据。
        prior_call = str(state.get("prior_call") or "").strip()
        prior_line = (
            f"- This pipeline already called this name earlier in this session: "
            f"{prior_call}. The data has not changed since. If you are about to move "
            "to the other side of Hold, name the evidence that was missed and say why "
            "it outweighs the earlier read in one sentence; if you cannot, the earlier "
            "call stands and you should keep it.\n"
            if prior_call
            else ""
        )

        intro = (
            "As the Portfolio Manager, perform a fast screening verification using the analyst "
            "reports and the trader's proposal. No separate bull/bear or risk debate was run; "
            "perform your own risk check."
            if screening_verification
            else "As the Portfolio Manager, synthesize the risk analysts' debate and deliver the final trading decision."
        )
        risk_block = (
            "**Screening verification:** no separate risk debate was run. Treat the analyst "
            "reports and trader proposal as the evidence; assess downside, invalidation and "
            "position sizing yourself.\n"
            if screening_verification
            else f"**Risk Analysts Debate History:**\n{history}\n"
        )

        prompt = f"""{intro}

{instrument_context}

{portfolio_context}
{get_horizon_instruction_from_state(state)}{get_data_integrity_instruction()}
---

**Rating Scale** (use exactly one):
- **Buy**: Strong conviction to enter or add to position
- **Overweight**: Favorable outlook, gradually increase exposure
- **Hold**: Keep the current position. This is the correct answer when the case is genuinely balanced, or when the evidence is too thin to price a move — it is a conclusion, not a refusal, and it must state what would tip the call either way
- **Underweight**: Reduce exposure, take partial profits
- **Sell**: Exit position or avoid entry

**Context:**
- Research Manager's investment plan: **{research_plan}**
- Trader's transaction proposal: **{trader_plan}**
{lessons_line}{prior_line}
{risk_block}

---

Ground every conclusion in specific evidence from the analysts. The risk debate always contains conflicting stances; deciding which is stronger is the job, so conflict alone is not a reason to Hold. Commit to the stronger case, sized by how decisively it wins. Choose Hold when the evidence is still balanced after that weighing, or too thin to support a call; do not force a direction to appear decisive, and do not treat Hold as a Buy with low confidence. A sell call on a name you would not actually short is a Hold, and a whole book leaning one way is a market view rather than one view per name. Weigh the analysts on their merits, independent of speaking order.

## Output

Write these sections, in this order, starting with the rating on its own line:

- **Rating**: exactly one of Buy / Overweight / Hold / Underweight / Sell
- **Confidence**: how decisively the evidence supports this call, 0.0-1.0 (0.8+ = little left to argue, 0.5-0.6 = a close call)
- **Price Target**: the level the call aims at, or "not provided" when no basis exists at all. Never a number without a basis; a Hold needs none. If your own thesis computes a value — a fair-value multiple, a DCF, a measured move — the target is that value; stopping at an earlier level is allowed only with one sentence saying why the position is closed there instead
- **Target Basis**: valuation / consensus / structural / none. A structural target — a measured move, a prior high or low, a gap edge, the far side of a range — is a real target: name the level it comes from. It is where the move ends, not where you would abandon the call: a level the thesis breaks on is the stop, never the target
- **Executive Summary**: the call and how to act on it
- **Investment Thesis**: the evidence that decided it, and what would change it

{NO_EXTERNAL_TOOLS}{get_language_instruction()}"""

        # The typed rating is the decision; the rendered text only carries it.
        # Read back from text, a rating the thesis quotes could replace it.
        decision = invoke_structured(structured_llm, prompt, "Portfolio Manager")
        if decision is not None:
            # The period is an input of this run, not a suggestion the model
            # may restate: it is written here so a rendered report cannot
            # carry a horizon the batch never asked for.
            decision.time_horizon = horizon_mod.render_hold(
                str(state.get("horizon") or horizon_mod.DEFAULT_HORIZON))
            final_trade_decision = render_pm_decision(decision)
            final_rating = decision.rating.value
        else:
            final_trade_decision = llm.invoke(prompt).content
            final_rating = parse_rating(final_trade_decision)

        new_risk_debate_state = {
            "history": risk_debate_state["history"],
            "aggressive_history": risk_debate_state["aggressive_history"],
            "conservative_history": risk_debate_state["conservative_history"],
            "neutral_history": risk_debate_state["neutral_history"],
            "latest_speaker": "Judge",
            "current_aggressive_response": risk_debate_state["current_aggressive_response"],
            "current_conservative_response": risk_debate_state["current_conservative_response"],
            "current_neutral_response": risk_debate_state["current_neutral_response"],
            "count": risk_debate_state["count"],
        }

        return {
            "risk_debate_state": new_risk_debate_state,
            "final_trade_decision": final_trade_decision,
            "final_rating": final_rating,
        }

    return portfolio_manager_node
