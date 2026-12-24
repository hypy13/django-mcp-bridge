(() => {
    const workspace = document.getElementById("mcp-bridge");
    const status = document.getElementById("mcp-bridge-status");
    const copyStatus = document.getElementById("mcp-bridge-copy-status");
    const transcript = document.getElementById("mcp-bridge-transcript");
    const stream = document.getElementById("mcp-bridge-stream");
    const chat = document.getElementById("mcp-bridge-chat-form");
    const upload = document.getElementById("mcp-bridge-upload-form");
    const tokenUsage = document.getElementById("mcp-bridge-usage");
    const composerUsage = document.getElementById("mcp-bridge-composer-usage");
    const language = document.documentElement.lang || undefined;
    const historyDate = new Intl.DateTimeFormat(language, {month: "short", day: "numeric"});
    const messageDate = new Intl.DateTimeFormat(language, {hour: "numeric", minute: "numeric"});
    const countFormat = new Intl.NumberFormat(language);
    const chatStreamType = "application/x-ndjson";

    workspace.classList.add("is-enhanced");

    const addChatModelLinks = workspace.querySelectorAll("[data-chat-model-add]");
    if (addChatModelLinks.length) {
        // The admin registers its related-object click handler on jQuery ready.
        const $ = window.django.jQuery;
        $(() => {
            $("#id_chat_setup_model").on("change", function () {
                if (this.value) window.location.reload();
            });
            for (const link of addChatModelLinks) link.hidden = false;
        });
    }

    function element(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function timeElement(format) {
        const now = new Date();
        const label = element("time", "", format.format(now));
        label.dateTime = now.toISOString();
        label.title = now.toLocaleString(language);
        return label;
    }

    async function copy(text, feedback) {
        try {
            await navigator.clipboard.writeText(text);
            feedback.textContent = status.dataset.copied;
        } catch {
            feedback.textContent = status.dataset.error;
        }
    }

    for (const button of workspace.querySelectorAll("[data-copy]")) {
        button.addEventListener("click", () => {
            copy(document.getElementById(button.dataset.copy).textContent.trim(), copyStatus);
        });
    }

    for (const switcher of workspace.querySelectorAll("[data-switcher]")) {
        const buttons = [...switcher.querySelectorAll("button")];
        function activate(active) {
            for (const button of buttons) {
                button.setAttribute("aria-pressed", String(button === active));
                document.getElementById(button.getAttribute("aria-controls")).hidden = button !== active;
            }
        }
        activate(buttons.find((button) => button.getAttribute("aria-pressed") === "true") || buttons[0]);
        for (const button of buttons) button.addEventListener("click", () => activate(button));
        switcher.hidden = false;
    }

    function updateTokenUsage({used, budget, remaining}) {
        const bar = tokenUsage.querySelector("progress");
        const hasBudget = budget !== null;
        bar.max = budget ?? 1;
        bar.value = used;
        bar.hidden = !hasBudget;
        for (const meter of [tokenUsage, composerUsage]) {
            meter.querySelector("[data-usage-used]").textContent = countFormat.format(used);
            meter.querySelector("[data-usage-remaining]").textContent = hasBudget ? countFormat.format(remaining) : "";
            meter.querySelector("[data-usage-limit]").hidden = !hasBudget;
            meter.querySelector("[data-usage-no-budget]").hidden = hasBudget;
        }
        const ring = composerUsage.querySelector(".mcp-bridge-usage-ring");
        ring.style.setProperty("--mcp-used", hasBudget ? `${Math.min(100, 100 * used / budget)}%` : "0%");
        ring.toggleAttribute("data-unbudgeted", !hasBudget);
    }

    if (composerUsage) {
        composerUsage.addEventListener("keydown", (event) => {
            if (event.key !== "Escape" || !composerUsage.open) return;
            event.preventDefault();
            composerUsage.open = false;
            composerUsage.querySelector("summary").focus();
        });
        document.addEventListener("click", (event) => {
            if (!composerUsage.contains(event.target)) composerUsage.open = false;
        });
    }

    function filter(input) {
        const list = document.getElementById(input.dataset.filter);
        const query = input.value.trim().toLocaleLowerCase(language);
        let hasMatch = false;
        for (const item of list.children) {
            const inactiveDraft = item.hasAttribute("data-draft") && !item.hasAttribute("aria-current");
            item.hidden = inactiveDraft || !item.textContent.toLocaleLowerCase(language).includes(query);
            if (!item.hidden) hasMatch = true;
        }
        list.parentElement.querySelector("[data-filter-empty]").hidden = hasMatch;
    }

    for (const input of workspace.querySelectorAll("[data-filter]")) {
        input.closest("label").hidden = false;
        input.addEventListener("input", () => filter(input));
    }

    const focusButton = document.getElementById("mcp-bridge-focus-toggle");
    if (focusButton) {
        const expandTitle = focusButton.title;
        const icon = focusButton.querySelector("i");
        function setFocusMode(active) {
            const atBottom = stream.scrollHeight - stream.clientHeight - stream.scrollTop <= 1;
            workspace.classList.toggle("is-focused", active);
            focusButton.setAttribute("aria-pressed", String(active));
            focusButton.title = active ? focusButton.dataset.restoreTitle : expandTitle;
            icon.classList.toggle("fa-expand", !active);
            icon.classList.toggle("fa-compress", active);
            if (atBottom) stream.scrollTop = stream.scrollHeight;
            focusButton.focus({preventScroll: true});
        }
        focusButton.addEventListener("click", () => setFocusMode(!workspace.classList.contains("is-focused")));
        workspace.addEventListener("keydown", (event) => {
            if (event.defaultPrevented || event.key !== "Escape" || !workspace.classList.contains("is-focused")) return;
            event.preventDefault();
            setFocusMode(false);
        });
        focusButton.hidden = false;
    }

    const settingsButton = document.getElementById("mcp-bridge-settings-toggle");
    settingsButton.hidden = false;

    for (const button of [settingsButton, ...workspace.querySelectorAll(".mcp-bridge-pane-toggle")]) {
        const panel = document.getElementById(button.getAttribute("aria-controls"));
        function setOpen(open) {
            panel.classList.toggle("is-open", open);
            button.setAttribute("aria-expanded", String(open));
        }
        function close() {
            setOpen(false);
            button.focus({preventScroll: true});
            button.scrollIntoView({block: "nearest"});
        }
        panel.querySelector("[data-close-pane]").addEventListener("click", close);
        setOpen(panel.classList.contains("is-open"));
        button.addEventListener("click", () => {
            const open = !panel.classList.contains("is-open");
            setOpen(open);
            if (open) {
                panel.querySelector("[data-close-pane]").focus({preventScroll: true});
                panel.scrollIntoView({block: "nearest"});
            }
        });
        panel.addEventListener("keydown", (event) => {
            if (event.key !== "Escape" || getComputedStyle(button).display === "none") return;
            close();
        });
    }

    function enhanceMessage(row) {
        const body = row.querySelector(".mcp-bridge-message-text");
        const text = body.textContent;
        if (row.dataset.role === "assistant") {
            transcript.dispatchEvent(new CustomEvent("mcp-bridge:render-reply", {detail: {body, text}}));
            const button = element("button", "mcp-bridge-copy-reply");
            button.type = "button";
            button.setAttribute("aria-label", transcript.dataset.copyLabel);
            button.title = transcript.dataset.copyLabel;
            const icon = element("i", "fa-regular fa-clipboard");
            icon.setAttribute("aria-hidden", "true");
            button.append(icon);
            button.addEventListener("click", () => copy(text, status));
            row.querySelector(".mcp-bridge-message-content").append(button);
        }
    }

    function enhanceToolTag(tag) {
        const text = tag.textContent;
        const separator = text.lastIndexOf(" · ");
        if (separator === -1) return;
        const outcome = text.slice(separator + 3);
        const result = element("span", "mcp-bridge-tool-outcome", outcome);
        result.dataset.completed = String(outcome === "completed");
        tag.replaceChildren(text.slice(0, separator), " · ", result);
    }

    function showToolActivity(tools) {
        if (!tools.length) return;
        const group = element("li", "mcp-bridge-tool-group");
        const tags = element("ul", "mcp-bridge-tool-tags");
        tags.setAttribute("aria-label", transcript.dataset.toolLabel);
        for (const tool of tools) {
            const tag = element("li", "mcp-bridge-tool-tag", tool);
            enhanceToolTag(tag);
            tags.append(tag);
        }
        group.append(tags);
        transcript.append(group);
    }

    function thinkingBlock(text, {open = false} = {}) {
        const details = element("details", "mcp-bridge-thinking");
        if (open) details.open = true;
        details.append(
            element("summary", "", transcript.dataset.thinkingLabel || "Thinking"),
            element("pre", "mcp-bridge-thinking-text", text),
        );
        return details;
    }

    function showMessage(role, text, totalTokens, {draft = false, reasoning = ""} = {}) {
        const row = element("li", "mcp-bridge-message");
        row.dataset.role = role;
        if (role === "assistant") {
            const icon = element("span", "mcp-bridge-sparkle", "✧");
            icon.setAttribute("aria-hidden", "true");
            row.append(icon);
        }
        const content = element("div", "mcp-bridge-message-content");
        const meta = element("div", "mcp-bridge-message-meta");
        meta.append(element("strong", "", transcript.dataset[role + "Label"]), timeElement(messageDate));
        content.append(meta);
        if (role === "assistant" && reasoning) content.append(thinkingBlock(reasoning));
        content.append(element("div", "mcp-bridge-message-text", text));
        if (role === "assistant" && Number.isSafeInteger(totalTokens) && totalTokens >= 0) {
            const usage = `${transcript.dataset.tokensUsed} ${countFormat.format(totalTokens)}`;
            content.append(element("div", "mcp-bridge-message-usage", usage));
        }
        row.append(content);
        if (draft) row.setAttribute("aria-hidden", "true");
        else enhanceMessage(row);
        transcript.append(row);
        return row;
    }

    function selectConversation(conversation) {
        const url = new URL(location.href);
        url.searchParams.set("conversation", conversation);
        history.replaceState(null, "", url);
        return url;
    }

    function updateConversation(result) {
        const url = selectConversation(result.conversation);
        const list = document.getElementById("mcp-bridge-conversations");
        let link = [...list.children].find((item) => item.dataset.conversation === result.conversation);
        if (!link) {
            link = document.createElement("a");
            link.href = url;
            link.dataset.conversation = result.conversation;
        }
        const current = list.querySelector('[aria-current="page"]');
        current?.removeAttribute("aria-current");
        link.setAttribute("aria-current", "page");
        const eventCount = countFormat.format(result.event_count);
        const toolCount = countFormat.format(result.tool_count);
        link.replaceChildren(
            element("span", "mcp-bridge-thread-title", result.title),
            timeElement(historyDate),
            element("small", "", `${list.dataset.events} ${eventCount} · ${list.dataset.toolRuns} ${toolCount}`),
        );
        list.prepend(link);
        filter(workspace.querySelector('[data-filter="mcp-bridge-conversations"]'));
        document.getElementById("mcp-bridge-chat-title").textContent = result.title;
        const deleteForm = document.getElementById("mcp-bridge-delete");
        deleteForm.elements.conversation.value = result.conversation;
        deleteForm.hidden = false;
    }

    async function* chatEvents(body) {
        const reader = body.pipeThrough(new TextDecoderStream()).getReader();
        let pending = "";
        try {
            while (true) {
                const {value, done} = await reader.read();
                if (done) return;
                const lines = (pending + value).split("\n");
                pending = lines.pop();
                for (const line of lines) yield JSON.parse(line);
            }
        } finally {
            await reader.cancel();
        }
    }

    function setupSkillPicker(prompt, resizePrompt) {
        const picker = document.getElementById("mcp-bridge-skill-picker");
        const list = document.getElementById("mcp-bridge-skill-list");
        const noMatches = picker.querySelector('[role="status"]');
        const options = [...list.children];
        let matches = [];
        let active = null;
        let dismissed = false;

        function command() {
            const match = prompt.value.match(/^\s*\/([a-z0-9-]*)(?=\s|$)/i);
            return match && prompt.selectionEnd <= match[0].length ? match : null;
        }

        function highlight(option) {
            active?.setAttribute("aria-selected", "false");
            active = option;
            if (active) {
                active.setAttribute("aria-selected", "true");
                prompt.setAttribute("aria-activedescendant", active.id);
            } else {
                prompt.removeAttribute("aria-activedescendant");
            }
        }

        function close() {
            picker.hidden = true;
            highlight(null);
        }

        function update() {
            const match = command();
            if (!match || dismissed || prompt.readOnly || document.activeElement !== prompt) {
                close();
                return;
            }
            const query = match[1].toLowerCase();
            matches = options.filter((option) => {
                option.hidden = !option.dataset.skill.includes(query);
                return !option.hidden;
            });
            picker.hidden = false;
            list.hidden = matches.length === 0;
            noMatches.hidden = matches.length > 0;
            if (!matches.includes(active)) {
                list.scrollTop = 0;
                highlight(matches[0] ?? null);
            }
        }

        function select(option) {
            const match = command();
            if (!match) return;
            const end = match[0].length;
            const followingSpace = prompt.value.slice(end).match(/^\s+/)?.[0] || "";
            prompt.setRangeText(`/${option.dataset.skill}${followingSpace || " "}`, 0, end + followingSpace.length, "end");
            close();
            resizePrompt();
        }

        function open() {
            dismissed = false;
            update();
        }

        prompt.addEventListener("input", open);
        prompt.addEventListener("focus", open);
        prompt.addEventListener("click", open);
        prompt.addEventListener("selectionchange", update);
        prompt.addEventListener("blur", close);
        list.addEventListener("mousedown", (event) => event.preventDefault());
        list.addEventListener("click", (event) => {
            const option = event.target.closest("[data-skill]");
            if (option) select(option);
        });
        prompt.addEventListener("keydown", (event) => {
            if (picker.hidden || event.isComposing || event.keyCode === 229) return;
            if (event.key === "Escape") {
                event.preventDefault();
                dismissed = true;
                close();
            } else if (active && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
                event.preventDefault();
                const step = event.key === "ArrowDown" ? 1 : -1;
                highlight(matches[(matches.indexOf(active) + step + matches.length) % matches.length]);
                active.scrollIntoView({block: "nearest"});
            } else if (active && !event.shiftKey && (event.key === "Enter" || event.key === "Tab")) {
                event.preventDefault();
                select(active);
            }
        });
        return close;
    }

    if (chat) {
        const fields = chat.elements;
        const prompt = fields.message;
        const button = chat.querySelector('button[type="submit"]');
        const deleteButton = document.querySelector("#mcp-bridge-delete button");
        const autoSizesPrompt = CSS.supports("field-sizing", "content");

        function resizePrompt() {
            if (autoSizesPrompt) return;
            prompt.style.blockSize = "0";
            prompt.style.blockSize = `${prompt.scrollHeight}px`;
        }

        prompt.addEventListener("input", resizePrompt);
        resizePrompt();
        const closeSkillPicker = setupSkillPicker(prompt, resizePrompt);

        for (const row of transcript.querySelectorAll(":scope > .mcp-bridge-message")) enhanceMessage(row);
        for (const tag of transcript.querySelectorAll(".mcp-bridge-tool-tag")) enhanceToolTag(tag);
        stream.scrollTop = stream.scrollHeight;
        for (const group of workspace.querySelectorAll(".mcp-bridge-starters")) group.hidden = false;
        for (const suggestion of workspace.querySelectorAll("[data-prompt]")) {
            suggestion.addEventListener("click", () => {
                if (prompt.readOnly) return;
                prompt.value = suggestion.dataset.prompt;
                resizePrompt();
                prompt.focus();
            });
        }
        prompt.addEventListener("keydown", (event) => {
            if (!event.defaultPrevented && event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
                event.preventDefault();
                if (!button.disabled && prompt.value.trim()) chat.requestSubmit(button);
            }
        });

        chat.addEventListener("submit", async (event) => {
            event.preventDefault();
            const message = prompt.value.trim();
            if (!message || button.disabled) return;
            const payload = {message, conversation: fields.conversation.value};
            if (fields.response_mode) payload.response_mode = fields.response_mode.value;
            button.disabled = true;
            deleteButton.disabled = true;
            prompt.readOnly = true;
            closeSkillPicker();
            status.textContent = status.dataset.waiting;
            let draft = null;
            let started = false;
            function showUserMessage() {
                document.getElementById("mcp-bridge-welcome").hidden = true;
                showMessage("user", message);
                stream.scrollTop = stream.scrollHeight;
                started = true;
            }
            try {
                const response = await fetch(chat.action, {
                    method: "POST",
                    headers: {
                        "Accept": chatStreamType,
                        "Content-Type": "application/json",
                        "X-CSRFToken": fields.csrfmiddlewaretoken.value,
                    },
                    body: JSON.stringify(payload),
                });
                let result;
                if (response.headers.get("Content-Type")?.startsWith(chatStreamType)) {
                    for await (const update of chatEvents(response.body)) {
                        if (update.type === "start") {
                            fields.conversation.value = update.conversation;
                            selectConversation(update.conversation);
                            showUserMessage();
                        } else if (update.type === "reasoning") {
                            if (!draft) draft = showMessage("assistant", "", undefined, {draft: true});
                            const content = draft.querySelector(".mcp-bridge-message-content");
                            let thinking = content.querySelector(".mcp-bridge-thinking-text");
                            if (!thinking) {
                                const block = thinkingBlock("", {open: true});
                                content.insertBefore(block, content.querySelector(".mcp-bridge-message-text"));
                                thinking = block.querySelector(".mcp-bridge-thinking-text");
                            }
                            thinking.append(update.text);
                            stream.scrollTop = stream.scrollHeight;
                        } else if (update.type === "delta") {
                            if (!draft) draft = showMessage("assistant", "", undefined, {draft: true});
                            draft.querySelector(".mcp-bridge-message-text").append(update.text);
                            stream.scrollTop = stream.scrollHeight;
                        } else if (update.type === "reset") {
                            draft?.remove();
                            draft = null;
                        } else if (update.type === "result") {
                            result = update;
                            break;
                        }
                    }
                    if (!result) throw new Error("Chat response ended early.");
                } else {
                    result = await response.json();
                }
                draft?.remove();
                if (result.token_usage) updateTokenUsage(result.token_usage);
                if (result.conversation) {
                    fields.conversation.value = result.conversation;
                    updateConversation(result);
                }
                if (!response.ok || result.error) {
                    status.textContent = result.error?.message || status.dataset.error;
                    return;
                }
                if (!started) showUserMessage();
                showToolActivity(result.tools);
                showMessage("assistant", result.reply, result.total_tokens, {reasoning: result.reasoning || ""});
                status.textContent = "";
                prompt.value = "";
                resizePrompt();
                stream.scrollTop = stream.scrollHeight;
            } catch {
                draft?.remove();
                status.textContent = status.dataset.error;
            } finally {
                button.disabled = false;
                deleteButton.disabled = false;
                prompt.readOnly = false;
                if (document.activeElement === document.body) prompt.focus({preventScroll: true});
            }
        });
    }

    if (upload) {
        const button = document.getElementById("mcp-bridge-attach");
        const attachment = button.parentElement;
        const file = upload.elements.file;
        const uploadStatus = document.getElementById("mcp-bridge-upload-status");

        attachment.hidden = false;
        button.addEventListener("click", () => {
            if (button.getAttribute("aria-disabled") !== "true") file.click();
        });
        file.addEventListener("change", () => {
            if (file.files.length) upload.requestSubmit();
        });
        attachment.addEventListener("pointerenter", () => attachment.removeAttribute("data-tooltip-dismissed"));
        button.addEventListener("focus", () => attachment.removeAttribute("data-tooltip-dismissed"));
        document.addEventListener("keydown", (event) => {
            if (event.key === "Escape" && attachment.matches(":hover, :focus-within")) {
                attachment.setAttribute("data-tooltip-dismissed", "");
            }
        });

        upload.addEventListener("submit", async (event) => {
            event.preventDefault();
            if (button.getAttribute("aria-disabled") === "true") return;
            button.setAttribute("aria-disabled", "true");
            uploadStatus.textContent = status.dataset.waiting;
            try {
                const response = await fetch(upload.action, {method: "POST", body: new FormData(upload)});
                const result = await response.json();
                uploadStatus.textContent = response.ok
                    ? uploadStatus.dataset.upload + " " + result.upload_id
                    : result.error?.message || status.dataset.error;
            } catch {
                uploadStatus.textContent = status.dataset.error;
            } finally {
                upload.reset();
                button.removeAttribute("aria-disabled");
            }
        });
    }
})();
