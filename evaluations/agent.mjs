import { createInterface } from "node:readline";
import { getLlama, LlamaChatSession } from "node-llama-cpp";

const llama = await getLlama({ gpu: false, build: "never" });
const model = await llama.loadModel({ modelPath: process.argv[2] });
const grammar = await llama.getGrammarFor("json");
const context = await model.createContext({ contextSize: 8192, threads: 4 });
const sequence = context.getSequence();
for await (const line of createInterface({ input: process.stdin })) {
    const { system, prompt } = JSON.parse(line);
    const session = new LlamaChatSession({ contextSequence: sequence, systemPrompt: system });
    const output = await session.prompt(prompt, {
        maxTokens: 160, temperature: 0, seed: 42, grammar, budgets: { thoughtTokens: 0 },
    });
    const tokens = model.tokenize(output).length;
    process.stdout.write(JSON.stringify({ output, tokens }) + "\n");
    session.dispose({ disposeSequence: false });
}
await context.dispose();
await model.dispose();
await llama.dispose();
