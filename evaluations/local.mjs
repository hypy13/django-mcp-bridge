import { readFileSync } from "node:fs";
import { getLlama, LlamaChatSession } from "node-llama-cpp";

const prompts = JSON.parse(readFileSync(0, "utf8"));
const llama = await getLlama({ gpu: false, build: "never" });
const model = await llama.loadModel({ modelPath: process.argv[2] });
const context = await model.createContext({ contextSize: 4096, threads: 4 });
const session = new LlamaChatSession({
    contextSequence: context.getSequence(),
    systemPrompt: prompts[0][0].content,
});
const results = [];
for (const [system, user] of prompts) {
    if (system.content !== prompts[0][0].content) throw new Error("Unexpected catalog change");
    session.resetChatHistory();
    const start = performance.now();
    const content = await session.prompt(user.content, {
        maxTokens: 128, temperature: 0, seed: 42, budgets: { thoughtTokens: 0 },
    });
    results.push({ content, ms: performance.now() - start, output_tokens: model.tokenize(content).length });
}
process.stdout.write(JSON.stringify(results));
await context.dispose();
await model.dispose();
await llama.dispose();
