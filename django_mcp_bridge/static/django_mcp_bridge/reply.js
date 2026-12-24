(() => {
    const transcript = document.getElementById("mcp-bridge-transcript");
    if (!transcript) return;

    const labels = transcript.dataset;
    const number = new Intl.NumberFormat(document.documentElement.lang || undefined, {maximumSignificantDigits: 6});
    const axisNumber = new Intl.NumberFormat(document.documentElement.lang || undefined, {
        notation: "compact",
        maximumSignificantDigits: 3,
    });

    function appendInline(parent, text) {
        const parts = text.split(/(`[^`\n]+`|\*\*[^*\n]+\*\*)/g);
        parts.forEach((part, index) => {
            if (index % 2 === 0) {
                parent.append(part);
                return;
            }
            const isCode = part.startsWith("`");
            const element = document.createElement(isCode ? "code" : "strong");
            const markerLength = isCode ? 1 : 2;
            element.textContent = part.slice(markerLength, -markerLength);
            parent.append(element);
        });
    }

    function tableCells(line) {
        if (!line?.includes("|")) return [];
        return line.trim().replace(/^\||(?<!\\)\|$/g, "")
            .split(/(?<!\\)\|/).map((cell) => cell.trim().replaceAll("\\|", "|"));
    }

    function renderTable(headers, rows, appendCell = appendInline) {
        const wrapper = document.createElement("div");
        wrapper.className = "mcp-bridge-table-wrap mcp-bridge-card";
        const table = document.createElement("table");
        table.className = "mcp-bridge-table";
        const header = table.createTHead().insertRow();
        for (const text of headers) {
            const cell = document.createElement("th");
            cell.scope = "col";
            appendCell(cell, text);
            header.append(cell);
        }
        const tbody = table.createTBody();
        for (const cells of rows) {
            const row = tbody.insertRow();
            for (const text of cells) appendCell(row.insertCell(), text);
        }
        wrapper.append(table);
        return wrapper;
    }

    function renderDirectResult(source) {
        let result;
        try {
            result = JSON.parse(source);
        } catch {
            return null;
        }
        if (!result || typeof result.title !== "string" || typeof result.note !== "string") return null;
        const hasTable = validTable(result);
        const hasChart = validChart(result.chart);
        if (!hasTable && !hasChart) return null;

        const table = hasTable ? document.createElement("div") : null;
        if (table) renderPage(table, hasChart ? {...result, note: ""} : result);
        const output = hasChart
            ? chartFigure(result.title, result.chart, table)
            : document.createElement("section");
        if (!hasChart) {
            const title = document.createElement("h3");
            title.textContent = result.title;
            output.append(title, table);
        }
        if (hasChart && result.note) {
            const note = document.createElement("p");
            note.textContent = result.note;
            output.append(note);
        }
        if (table && typeof result.query_id === "string"
            && /^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(result.query_id)) {
            addQueryControls(output, table, result);
        }
        return output;
    }

    function validTable(result) {
        return Array.isArray(result.columns) && result.columns.length >= 1 && result.columns.length <= 20
            && result.columns.every((column) => typeof column === "string")
            && Array.isArray(result.rows) && result.rows.length <= 100
            && result.rows.every((row) => Array.isArray(row) && row.length === result.columns.length
                && row.every((cell) => cell === null || ["string", "number", "boolean"].includes(typeof cell)));
    }

    function renderPage(table, page) {
        table.replaceChildren();
        if (page.rows.length) {
            table.append(renderTable(page.columns, page.rows, (cell, value) => {
                cell.textContent = value == null ? "" : String(value);
            }));
        }
        if (page.note) {
            const note = document.createElement("p");
            note.textContent = page.note;
            table.append(note);
        }
    }

    function addQueryControls(output, table, result) {
        const controls = document.createElement("div");
        controls.className = "mcp-bridge-query-controls";
        const exportLink = document.createElement("a");
        exportLink.className = "btn btn-sm";
        exportLink.textContent = labels.exportCsv;
        exportLink.href = labels.queryExport.replace("00000000-0000-0000-0000-000000000000", result.query_id);
        controls.append(exportLink);
        output.append(controls);
        if (!Number.isInteger(result.offset)) return;

        const prev = document.createElement("button");
        const next = document.createElement("button");
        prev.type = next.type = "button";
        prev.className = next.className = "btn btn-sm";
        prev.textContent = labels.previous;
        next.textContent = labels.next;
        const status = document.createElement("span");
        status.setAttribute("role", "status");
        controls.prepend(prev, next);
        controls.append(status);
        let page = result;
        const priorOffsets = page.offset > 0 ? [0] : [];
        function updateButtons() {
            prev.disabled = !priorOffsets.length;
            next.disabled = !Number.isInteger(page.next_offset);
        }
        async function loadPage(offset, forward) {
            const url = new URL(
                labels.queryPage.replace("00000000-0000-0000-0000-000000000000", result.query_id),
                window.location.href,
            );
            url.searchParams.set("offset", String(offset));
            prev.disabled = next.disabled = true;
            status.textContent = labels.loadingPage;
            try {
                const response = await fetch(url, {headers: {"Accept": "application/json"}});
                if (!response.ok) throw new Error();
                const updated = await response.json();
                if (!validTable(updated) || updated.offset !== offset) throw new Error();
                if (forward) priorOffsets.push(page.offset);
                else priorOffsets.pop();
                page = updated;
                renderPage(table, page);
                status.textContent = labels.pageLoaded;
            } catch {
                status.textContent = labels.pageFailed;
            } finally {
                updateButtons();
                const trigger = forward ? next : prev;
                (trigger.disabled ? (forward ? prev : next) : trigger).focus();
            }
        }
        prev.addEventListener("click", () => loadPage(priorOffsets.at(-1), false));
        next.addEventListener("click", () => loadPage(page.next_offset, true));
        updateButtons();
    }

    function addSvg(parent, name, attributes, text) {
        const element = document.createElementNS("http://www.w3.org/2000/svg", name);
        for (const [attribute, value] of Object.entries(attributes)) element.setAttribute(attribute, value);
        if (text !== undefined) element.textContent = text;
        parent.append(element);
        return element;
    }

    function plotSeries(svg, names, values, mode) {
        const width = Math.max(568, names.length * 48 + 66);
        const left = 58;
        const bottom = 176;
        const height = 152;
        const step = (width - left - 12) / names.length;
        const scale = Math.max(...values.map(Math.abs)) || 1;
        const scaled = values.map((value) => value / scale);
        const min = Math.min(0, ...scaled);
        const max = Math.max(0, ...scaled) || (min === 0 ? 1 : 0);
        const y = (value) => bottom - (value - min) / (max - min) * height;
        const points = scaled.map((value, index) => [left + step * (index + 0.5), y(value)]);

        svg.classList.toggle("mcp-bridge-dense-plot", names.length > 10);
        svg.setAttribute("viewBox", `0 0 ${width} 210`);
        for (let tick = 0; tick <= 4; tick++) {
            const value = min + (max - min) * tick / 4;
            const position = y(value);
            addSvg(svg, "line", {x1: left, x2: width - 12, y1: position, y2: position, stroke: "var(--mcp-border)"});
            addSvg(svg, "text", {x: left - 8, y: position + 4, "text-anchor": "end"}, axisNumber.format(value * scale));
        }
        if (mode === "line") {
            addSvg(svg, "polyline", {points: points.map((point) => point.join(",")).join(" "),
                fill: "none", stroke: "var(--mcp-accent)", "stroke-width": 2.5});
        }
        points.forEach(([x, top], index) => {
            const tone = "var(--mcp-accent)";
            const baseline = y(0);
            const mark = mode === "bar"
                ? addSvg(svg, "rect", {x: x - step * 0.33, y: Math.min(top, baseline),
                    width: step * 0.66, height: Math.max(1, Math.abs(baseline - top)), rx: 4, fill: tone, opacity: .88})
                : addSvg(svg, "circle", {cx: x, cy: top, r: 4, fill: tone});
            addSvg(mark, "title", {}, `${names[index]}: ${number.format(values[index])}`);
            const maxLength = Math.max(4, Math.floor(step / 7));
            const label = names[index].length > maxLength ? names[index].slice(0, maxLength - 1) + "…" : names[index];
            addSvg(svg, "text", {x, y: bottom + 18, "text-anchor": "middle"}, label);
        });
    }

    const donutColors = ["#ffa30b", "#f5cd62", "#34dfaa", "#63b6f7", "#b39af5", "#ff8297", "#d6bd96"];

    function plotDonut(svg, names, values) {
        svg.classList.remove("mcp-bridge-dense-plot");
        svg.setAttribute("viewBox", "0 0 568 210");
        const scale = Math.max(...values);
        const weights = values.map((value) => value / scale);
        const total = weights.reduce((sum, value) => sum + value, 0);
        let offset = 0;
        weights.forEach((weight, index) => {
            if (weight === 0) return;
            const fraction = weight / total * 100;
            const segment = addSvg(svg, "circle", {
                cx: 284, cy: 105, r: 71, fill: "none", "stroke-width": 31,
                stroke: donutColors[index % donutColors.length], pathLength: 100,
                "stroke-dasharray": `${fraction} ${100 - fraction}`,
                "stroke-dashoffset": -offset, transform: "rotate(-90 284 105)",
            });
            addSvg(segment, "title", {}, `${names[index]}: ${number.format(values[index])}`);
            offset += fraction;
        });
    }

    function renderChart(text) {
        let data;
        try {
            data = JSON.parse(text);
        } catch {
            return null;
        }
        if (typeof data?.title !== "string" || !data.title.trim() || !validChart(data)) return null;
        return chartFigure(data.title, data);
    }

    function validChart(data) {
        return Array.isArray(data?.labels) && Array.isArray(data.values) && data.values.length === data.labels.length
            && data.labels.length >= 1 && data.labels.length <= 50
            && data.labels.every((label) => typeof label === "string") && data.values.every(Number.isFinite);
    }

    function chartFigure(heading, data, table = null) {
        const figure = document.createElement("figure");
        figure.className = "mcp-bridge-figure mcp-bridge-card";
        const caption = document.createElement("figcaption");
        const title = document.createElement("span");
        title.textContent = heading;
        const controls = document.createElement("div");
        controls.className = "mcp-bridge-segments";
        caption.append(title, controls);

        const plot = document.createElement("div");
        plot.className = "mcp-bridge-plot";
        const svg = addSvg(plot, "svg", {"aria-hidden": "true", focusable: "false"});
        const modes = table ? ["table", "bar", "line"] : ["bar", "line"];
        if (data.values.every((value) => value >= 0) && data.values.some((value) => value > 0)) modes.push("donut");
        const details = document.createElement("details");
        function selectMode(mode) {
            for (const item of controls.children) item.setAttribute("aria-pressed", String(item.dataset.mode === mode));
            if (table) table.hidden = mode !== "table";
            plot.hidden = details.hidden = mode === "table";
            if (mode === "table") return;
            svg.replaceChildren();
            if (mode === "donut") plotDonut(svg, data.labels, data.values);
            else plotSeries(svg, data.labels, data.values, mode);
        }
        for (const mode of modes) {
            const button = document.createElement("button");
            button.type = "button";
            button.textContent = labels[mode];
            button.dataset.mode = mode;
            button.addEventListener("click", () => selectMode(mode));
            controls.append(button);
        }
        selectMode(modes.includes(data.default_view) ? data.default_view : "bar");
        details.className = "mcp-bridge-plot-data";
        const summary = document.createElement("summary");
        summary.textContent = labels.chartData;
        const list = document.createElement("ul");
        data.labels.forEach((label, index) => {
            const item = document.createElement("li");
            item.textContent = `${label}: ${number.format(data.values[index])}`;
            list.append(item);
        });
        details.append(summary, list);
        figure.append(caption, plot, details);
        if (table) figure.append(table);
        return figure;
    }

    function renderReview(source) {
        const id = source.trim();
        if (!/^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(id)) return null;
        const link = document.createElement("a");
        link.className = "btn btn-sm";
        link.href = labels.reviewUrl.replace("00000000-0000-0000-0000-000000000000", id);
        link.textContent = labels.reviewLabel;
        return link;
    }

    function renderReply(body, text) {
        const lines = text.replaceAll("\r\n", "\n").split("\n");
        const output = document.createDocumentFragment();
        const prose = [];
        function flushProse() {
            appendInline(output, prose.join("\n").replace(/^\n+|\n+$/g, ""));
            prose.length = 0;
        }
        let index = 0;
        while (index < lines.length) {
            const line = lines[index];
            const fence = /^\s*```([\w-]*)\s*$/.exec(line);
            const close = fence ? lines.findIndex((item, position) => position > index && /^\s*```\s*$/.test(item)) : -1;
            if (close !== -1) {
                const source = lines.slice(index + 1, close).join("\n");
                const rendered = fence[1] === "chart" ? renderChart(source)
                    : fence[1] === "daisy-result" ? renderDirectResult(source)
                    : fence[1] === "daisy-review" ? renderReview(source) : null;
                const block = rendered || document.createElement("pre");
                if (!rendered) block.textContent = source;
                flushProse();
                output.append(block);
                index = close + 1;
                continue;
            }

            const headers = tableCells(line);
            const rules = tableCells(lines[index + 1]);
            if (headers.length && headers.length === rules.length && rules.every((rule) => /^:?-{3,}:?$/.test(rule))) {
                const rows = [];
                index += 2;
                while (index < lines.length) {
                    const cells = tableCells(lines[index]);
                    if (cells.length !== headers.length) break;
                    rows.push(cells);
                    index++;
                }
                flushProse();
                output.append(renderTable(headers, rows));
                continue;
            }

            prose.push(line);
            index++;
        }
        flushProse();
        body.replaceChildren(output);
    }

    transcript.addEventListener("mcp-bridge:render-reply", (event) => renderReply(event.detail.body, event.detail.text));
})();
