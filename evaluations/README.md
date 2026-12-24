# Evaluating the shop

See [measured results and limitations](RESULTS.md) for the local sample.

Run commands from the source checkout using an installed package. Only synthetic shop records are used.

## Reference workflows

```sh
python -m django test evaluations --settings=examples.shop.settings
```

[shop.xml](shop.xml) contains ten independent questions and exact answers. The test seeds a fresh database and uses the Python MCP client to initialize the ASGI service, discover tools and execute each reference workflow. It requires read-only annotations, validates output schemas and compares answers directly with XML. It checks a known invalid sort and recovery, and includes an internal order outside the reporter's queryset. A passing result verifies the tool workflows. Model-generated answers require a separate agent run.

## Inspector smoke test

```sh
python -m pip install uvicorn
npm install --prefix /tmp/shop-client @modelcontextprotocol/inspector@2.20.0
PATH="/tmp/shop-client/node_modules/.bin:$PATH" python -m evaluations.inspector
```

The smoke test creates an isolated temporary database and private client configuration, starts a loopback server, asks the Inspector CLI to discover tools and checks the visible order count. The server stops after the check.

## Local routing benchmark

Use locally stored GGUF models and Node.js. Put the runner beside the temporary npm installation. The model files remain outside the repository.

```sh
npm install --prefix /tmp/shop-client node-llama-cpp@3.22.4
cp evaluations/local.mjs /tmp/shop-client/
python -m evaluations.routing --runner /tmp/shop-client/local.mjs /path/to/model-a.gguf /path/to/model-b.gguf
```

The runner constructs the production routing prompt from the shop catalog and default chat skills. It resets history for every question, uses four CPU threads, temperature zero, seed 42 and a maximum 128 generated tokens. It sends only the prompt and question to the model. Answers and expected tools stay in Python.

A primary hit means the effective route contains at least one acceptable initial tool. Additional discovery tools are allowed. The report also counts invalid router responses, extra selections, median inference latency and visible output tokens. Extra selections are a proxy for unnecessary context. They do not prove a tool was actually invoked. Measure final answer accuracy independently with the XML tasks.

## End-to-end chat benchmark

To measure actual tool calls and final answers, run the local provider bridge with the same model files.

```sh
cp evaluations/agent.mjs /tmp/shop-client/
python -m evaluations.agent --runner /tmp/shop-client/agent.mjs /path/to/model-a.gguf /path/to/model-b.gguf
```

This benchmark uses the package's chat loop, router, permission checks, tool execution and audit records. It substitutes a local JSON provider for the network call. The bridge allows one tool per generation, uses a JSON grammar, an 8,192-token context and a 160-token generation cap. Every question starts in a new conversation. The bridge asks for an exact answer after tool use. Its results are specific to these inference settings.

The report counts exact final strings, turns with at least one successful audited tool call, repeated identical calls, tool failures, subsequent recovery, invalid provider messages and visible generated tokens. The first timing includes model startup. Investigate repeated calls to determine whether they were necessary. A matching answer alone does not establish that the model queried the right data.

The routing score measures the effective initial selection after the application's parser, including the aggregate helper for list queries involving counts or totals. The router suggests up to three starting tools. The provider bridge uses the standard permissive chat configuration to expose unsupported answers during evaluation. Deployments can enable `CHAT_REQUIRE_TOOL_RESULT` to withhold those responses. A model that cannot invoke tools reliably is unsuitable for autonomous administrative work.
