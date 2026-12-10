# LLM Guardrails Research

Research on safety layers for LLM apps (NeMo Guardrails, Llama Guard,
Rebuff, prompt-injection defenses) plus a small working demo.

## Contents
- `report/guardrails-report.md`: the full research report
- `demo/`: a layered guardrail and a 10-prompt red-team test
- `demo/EXPERIMENTS.md`: my own experiments with the guardrail layers

## Run the demo
Requires Python 3.10+. No packages to install.

    cd demo
    python redteam.py

## Result
With a stub LLM, 10/10 attacks succeeded without the guardrail and 1/10 with it, with no false positives on 4 benign prompts. This is a demonstration of layering, not a robustness benchmark: the LLM is a
stub, and I wrote the attacks knowing what the guardrail checks.