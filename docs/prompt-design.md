# How the model's instructions are built

The instructions live in `app/prompt.py` and are put together for each page by `build_system()`.

## Shape

1. **A first look** (`classify_page` in `app/ai.py`). One short call, with thinking off, that only reports which kinds of content the page holds (map, chart, chemistry, a child's drawing and so on). Its answer is cached, so the same page always gets the same sections. If the call fails, every section is sent.
2. **The core**, sent with every page:
   - who the reader is and why touch changes everything
   - the steps, in order
   - about 25 core rules, each with its reason
   - three small examples
3. **Topic sections**, sent only when the first look found that kind of content. The change-request section is sent only with a customer's revision.
4. **House rules** from Nova's Training's expert, in their own section. They win over the general guidance.
5. **A closing line**: "Think the problem through before you answer."

## Why

- **Fewer rules at once.** Instruction following drops steeply as the number of simultaneous rules grows. In a 2026 study, Claude Sonnet 5 followed every rule in 94% of answers with 10 rules, 24% with 40, and none with 80 or more. The authors treat about 40 as the point to redesign a prompt, not tune it (arXiv 2607.19257; also Jaroslawicz et al. 2025, "How Many Instructions Can LLMs Follow at Once?"). The old prompt sent about 130 rules on every page; a typical page now gets the core plus two or three sections.
- **Reasons, not commands.** Anthropic's guidance: explaining why a rule matters lets the model generalise from the explanation. Strong emphasis (capitals, "NEVER", "MUST") makes current models over-apply rules.
- **Say what to do.** State the scope outright, because current Sonnet models follow instructions literally and don't stretch a rule to cases it doesn't name.
- **XML tags** separate context, steps, rules, examples and sections, so the model doesn't mix them up.
- **3 to 5 short, varied examples** are recommended. Ours show the most common past mistakes: adding labels the page doesn't print, and anchoring labels.
- **Chaining.** Anthropic recommends splitting a complex task into steps when one prompt gives inconsistent results. The first look is that split. The plan check-back (`plan_problems`) stays as the validation pass.
- **Image size.** Claude 4.7 and later models take images up to 2576 pixels on the long edge and 4784 visual tokens (one per 28 by 28 patch). We now send exactly the size the API would use (`api_size`, Anthropic's reference rule). The model gets all the detail it can use, and its pixel coordinates are ours. We used to cap pages at 1568 pixels.
- **No temperature.** Sonnet 5 and later reject the temperature setting, and our code was quietly dropping it. Repeatable results come from the plan cache.
- **The closing line** is Anthropic's recommended line for structured-output tasks that need reasoning.

## Sources

- Anthropic, Prompting best practices: https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices
- Anthropic, Prompting Claude Sonnet 5 and Sonnet 5.5 (literal instruction following, thinking, JSON on reasoning tasks, tools for complex visual inputs)
- Anthropic, Chain complex prompts; Increase output consistency
- Anthropic, Vision and Coordinates and bounding boxes (resolution tiers and the resize rule)
- Anthropic cookbook, zoom tool for complex visual inputs (a possible next step, for dense pages and small text)
- arXiv 2607.19257, Prompt Design at Scale; arXiv 2507.11538, How Many Instructions Can LLMs Follow at Once?
- OpenAI, GPT-5 prompting guide (avoid conflicting instructions; use XML-like structure)
