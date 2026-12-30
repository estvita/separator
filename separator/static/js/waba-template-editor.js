// The form of a WhatsApp template: its fields are read from Meta's components in the hidden field and written back there.
// What the form has no fields for stays in the components as it was.
(() => {
  const byId = id => document.getElementById(id);
  // Limits: developers.facebook.com/documentation/business-messaging/whatsapp/templates/components, "Template review" and
  // "Supported media types" (a document: ours); the exact ones are the refusals of the Message Templates API (2026-12-30).
  // The lengths of the fields are in the page.
  const MAX_BUTTONS = 10;
  const MAX_OF_KIND = {URL: 2, CALL: 1};
  const kindOf = type => type === "PHONE_NUMBER" || type === "VOICE_CALL" ? "CALL" : type;
  const TEXT_LENGTH = {VOICE_CALL: 20};
  const FILE_MB = {IMAGE: 5, VIDEO: 16, GIF: 16, DOCUMENT: 25};
  const FILE_TYPES = {IMAGE: "image/jpeg,image/png", VIDEO: "video/mp4", GIF: "video/mp4", DOCUMENT: "application/pdf"};
  // The fields of a button besides its type and text; true: required.
  const BUTTON_FIELDS = {QUICK_REPLY: {}, URL: {url: true}, PHONE_NUMBER: {phone_number: true}, VOICE_CALL: {ttl_minutes: false}};

  const form = byId("template-editor");
  const hidden = byId("id_components");
  const category = byId("id_category");
  const language = byId("id_language");
  const messageFields = byId("message-fields");
  const codeFields = byId("code-fields");
  const variableType = byId("variable-type");
  const headerFormat = byId("header-format");
  const headerFile = byId("id_header_file");
  const body = byId("body-text");
  const footer = byId("footer-text");
  const buttonList = byId("template-buttons");

  let source = [];
  try {
    source = JSON.parse(hidden.value) || [];
  } catch { /* an empty form */ }
  const typeOf = part => String(part?.type).toUpperCase();
  const isCode = () => category.value === "AUTHENTICATION";
  const saved = Object.fromEntries(["HEADER", "BODY", "FOOTER", "BUTTONS"].map(
    type => [type, source.find(part => typeOf(part) === type) || {}]));
  const others = source.filter(part => !(typeOf(part) in saved));

  function select(list, value) {
    if (value && ![...list.options].some(option => option.value === value)) list.add(new Option(value, value));
    list.value = value || "";
  }

  function toggle(fields, visible) {
    fields.hidden = fields.disabled = !visible;
  }

  // Variables ---------------------------------------------------------------------------------------

  const VARIABLE = /\{\{(\d+|[a-z][a-z0-9_]*)\}\}/g;
  const EMOJI = /(?![©®™])\p{Extended_Pictographic}|\p{Regional_Indicator}/u;
  // A pair of marks around a text, as WhatsApp formats it.
  const FORMATTING = /```[^]+?```|(?<![\p{L}\p{N}])([*_~])(?=\S)([^\n]*?\S)\1(?![\p{L}\p{N}])/u;

  function variables(text) {
    return [...new Set(Array.from(text.matchAll(VARIABLE), match => match[1]))];
  }

  // The rule of Meta the text breaks: a data-* message of the form, or nothing.
  function brokenRule(text) {
    if (/\{\{|\}\}/.test(text.replace(VARIABLE, ""))) return "braces";
    const names = variables(text);
    const numbers = names.filter(name => /^\d+$/.test(name)).map(Number);
    if (variableType.value === "names") return numbers.length ? "names" : "";
    if (numbers.length < names.length) return "numbers";
    return numbers.some(number => number < 1 || number > numbers.length) ? "order" : "";
  }

  // How many words a text lacks for its variables: Meta wants 3 for each and 1 more, the variables are words too.
  const missingWords = text => variables(text).length * 3 + 1 - text.trim().split(/\s+/).length;

  function brokenBodyRule(text) {
    if (/^[\s*_~]*\{\{|\}\}[\s*_~.!?]*$/.test(text)) return "edges";
    if (variables(text).length && missingWords(text) > 0) return "words";
    return /\n{3}/.test(text) ? "lines" : "";
  }

  function check(input, rule) {
    const message = rule ? form.dataset[rule].replace("{words}", missingWords(input.value)) : "";
    input.setCustomValidity(message);
    const note = input.id && form.querySelector(`[data-error="${input.id}"]`);
    if (note) note.textContent = message;
  }

  function checkTexts() {
    const header = byId("header-text");
    const plain = !header.value.includes("*") && !EMOJI.test(header.value) && !FORMATTING.test(header.value);
    check(header, brokenRule(header.value) || (variables(header.value).length > 1 ? "one" : plain ? "" : "plain"));
    check(body, brokenRule(body.value) || brokenBodyRule(body.value));
    check(footer, /\{\{|\}\}/.test(footer.value) || EMOJI.test(footer.value) ? "none" : "");
    for (const counter of form.querySelectorAll("[data-count]")) {
      const input = byId(counter.dataset.count);
      const limit = Number(input.dataset.limit ??= input.maxLength);
      // Meta counts a variable as one character.
      const extra = (input.value.match(VARIABLE) || []).reduce((sum, variable) => sum + variable.length - 1, 0);
      input.maxLength = limit + extra;
      counter.textContent = `${input.value.length - extra}/${limit}`;
    }
  }

  function examplesOf(part, component) {
    const example = component.example || {};
    const positional = (example[part + "_text"] || []).flat().map((value, index) => [index + 1, value]);
    const named = (example[part + "_text_named_params"] || []).map(item => [item.param_name, item.example]);
    return Object.fromEntries([...positional, ...named]);
  }

  function showExamples(part, values = {}) {
    const box = byId(part + "-examples");
    const typed = Object.fromEntries(Array.from(box.querySelectorAll("input"), input => [input.dataset.variable, input.value]));
    box.replaceChildren(...variables(byId(part + "-text").value).map(name => {
      const field = byId("example-field").content.firstElementChild.cloneNode(true);
      const input = field.querySelector("input");
      field.querySelector("span").textContent = "{{" + name + "}}";
      // Not the name of the field: a variable {{name}} would go to the server as the name of the template.
      input.dataset.variable = name;
      input.value = typed[name] ?? values[name] ?? "";
      return field;
    }));
  }

  function textPart(part, component) {
    const {example, ...result} = component;
    result.text = byId(part + "-text").value;
    const inputs = [...byId(part + "-examples").querySelectorAll("input")];
    if (inputs.some(input => !/^\d+$/.test(input.dataset.variable))) {
      result.example = {[part + "_text_named_params"]: inputs.map(input => ({param_name: input.dataset.variable, example: input.value}))};
    } else if (inputs.length) {
      const values = inputs.sort((a, b) => a.dataset.variable - b.dataset.variable).map(input => input.value);
      result.example = {[part + "_text"]: part === "body" ? [values] : values};
    }
    return result;
  }

  // The first free variable of the chosen type: a number is counted in its own text, a name is one for the template.
  function freeVariable(part) {
    const byName = variableType.value === "names";
    const used = (byName ? ["header", "body"] : [part]).flatMap(name => variables(byId(name + "-text").value));
    let name = byName ? "name" : "1";
    for (let next = 1; used.includes(name); next += 1) name = byName ? "name_" + next : String(next);
    return name;
  }

  // A template has variables of one type: those of the other type get a new name, their sample values stay.
  function convertVariables() {
    const byName = variableType.value === "names";
    for (const part of ["header", "body"]) {
      const input = byId(part + "-text");
      const values = Object.fromEntries(Array.from(byId(part + "-examples").querySelectorAll("input"), item => [item.dataset.variable, item.value]));
      for (const old of variables(input.value).filter(name => /^\d+$/.test(name) === byName)) {
        const name = freeVariable(part);
        input.value = input.value.replaceAll("{{" + old + "}}", "{{" + name + "}}");
        values[name] = values[old];
      }
      showExamples(part, values);
    }
    checkTexts();
  }

  function addVariable(part) {
    const input = byId(part + "-text");
    const byName = variableType.value === "names";
    const name = freeVariable(part);
    const start = input.selectionStart;
    input.setRangeText("{{" + name + "}}", start, input.selectionEnd, "end");
    showExamples(part);
    checkTexts();
    input.focus();
    // A name is only a start: it is selected to be typed over.
    if (byName) input.setSelectionRange(start + 2, start + 2 + name.length);
  }

  // Lowercase Latin letters, digits and underscores: what Meta takes as the name of a template.
  function latinName({target}) {
    const clean = text => text.toLowerCase().replace(/[\s-]+/g, "_").replace(/[^a-z0-9_]/g, "");
    const position = clean(target.value.slice(0, target.selectionStart)).length;
    if (clean(target.value) === target.value) return;
    target.value = clean(target.value);
    target.setSelectionRange(position, position);
  }

  // Header ------------------------------------------------------------------------------------------

  const headerKept = () => saved.HEADER.format === headerFormat.value;

  function headerPart() {
    const format = headerFormat.value;
    const component = {...(headerKept() ? saved.HEADER : {}), type: "HEADER", format};
    return format === "TEXT" ? textPart("header", component) : component;
  }

  // The browser knows no type of some files: the server checks the content of every file.
  const fits = file => !file.type || (FILE_TYPES[headerFormat.value] || "").split(",").includes(file.type);

  function showHeader() {
    const format = headerFormat.value;
    const hasSample = headerKept() && Boolean(saved.HEADER.example);
    toggle(byId("header-text-fields"), format === "TEXT");
    toggle(byId("header-file-fields"), format in FILE_TYPES);
    headerFile.accept = FILE_TYPES[format] || "";
    headerFile.required = !hasSample;
    const file = headerFile.files[0];
    check(headerFile, !file ? "" : !fits(file) ? "type" : file.size > FILE_MB[format] * 1024 * 1024 ? "size" : "");
    for (const hint of byId("header-file-fields").querySelectorAll("[data-format]")) {
      hint.hidden = !hint.dataset.format.split(" ").includes(format);
    }
    byId("current-sample").hidden = !hasSample;
  }

  // Buttons -----------------------------------------------------------------------------------------

  function addButton(button = {type: "QUICK_REPLY"}) {
    const row = byId("button-row").content.firstElementChild.cloneNode(true);
    const field = name => row.querySelector(`[data-field="${name}"]`);
    const inputs = [...row.querySelectorAll("input")];
    select(field("type"), button.type);
    for (const input of inputs) input.value = [button[input.dataset.field] ?? ""].flat()[0];

    function show() {
      const type = field("type").value;
      const wanted = BUTTON_FIELDS[type] || {};
      for (const input of inputs) {
        const name = input.dataset.field;
        const visible = name === "text" ? type in BUTTON_FIELDS || "text" in button
          : name === "example" ? type === "URL" && field("url").value.includes("{{") : name in wanted;
        input.parentElement.hidden = input.disabled = !visible;
        input.required = visible && wanted[name] !== false && !(name === "text" && type === "VOICE_CALL");
      }
      field("text").maxLength = TEXT_LENGTH[type] || 40;
      const {url, phone_number: phone} = Object.fromEntries(inputs.map(input => [input.dataset.field, input]));
      check(url, type !== "URL" || /^https?:\/\/[^\s{}]+(\{\{(1|[a-z][a-z0-9_]*)\}\})?$/.test(url.value) ? "" : "link");
      check(phone, type !== "PHONE_NUMBER" || /^\+?\d{7,15}$/.test(phone.value) ? "" : "phone");
    }

    row.read = () => {
      const type = field("type").value;
      const result = type === button.type ? {...button} : {type};
      if (type === "URL") delete result.example;
      if (type === "VOICE_CALL") delete result.ttl_minutes;
      for (const input of inputs.filter(input => !input.disabled && input.value)) {
        const name = input.dataset.field;
        result[name] = name === "example" ? [input.value] : name === "ttl_minutes" ? Number(input.value) : input.value;
      }
      return result;
    };
    row.addEventListener("input", () => {
      show();
      showLimits();
    });
    field("type").addEventListener("change", () => {
      group();
      showLimits();
      field("type").focus();
    });
    row.querySelector("button").onclick = () => {
      row.remove();
      showLimits();
    };
    buttonList.append(row);
    show();
    showLimits();
  }

  const rowType = row => row.querySelector("select").value;

  // Meta takes quick replies only side by side: the kind of the first button goes first.
  function group() {
    const rows = [...buttonList.children];
    const isReply = row => rowType(row) === "QUICK_REPLY";
    const first = rows.length > 0 && isReply(rows[0]);
    buttonList.append(...rows.filter(row => isReply(row) === first), ...rows.filter(row => isReply(row) !== first));
  }

  function showLimits() {
    const rows = [...buttonList.children];
    byId("add-button").disabled = rows.length >= MAX_BUTTONS;
    const texts = rows.map(row => row.querySelector('[data-field="text"]'));
    for (const [index, row] of rows.entries()) {
      for (const option of row.querySelector("select").options) {
        const count = rows.filter(other => other !== row && kindOf(rowType(other)) === kindOf(option.value)).length;
        option.disabled = count >= (MAX_OF_KIND[kindOf(option.value)] || MAX_BUTTONS);
      }
      const text = texts[index].value;
      const repeated = text && texts.some((other, place) => place < index && other.value === text);
      check(texts[index], /\{\{|\}\}|\*/.test(text) || EMOJI.test(text) || FORMATTING.test(text) ? "button" : repeated ? "repeated" : "");
      const wrong = [...row.querySelectorAll("input")].find(input => !input.disabled && input.value && input.validity.customError);
      row.querySelector("[data-error]").textContent = wrong?.validationMessage || "";
    }
  }

  // Confirmation code -------------------------------------------------------------------------------

  function codeParts() {
    const minutes = Number(byId("code-minutes").value);
    const text = byId("code-button").value.trim();
    return [
      {type: "BODY", add_security_recommendation: byId("code-warning").checked},
      ...(minutes ? [{type: "FOOTER", code_expiration_minutes: minutes}] : []),
      {type: "BUTTONS", buttons: [{type: "OTP", otp_type: "COPY_CODE", ...(text ? {text} : {})}]},
    ];
  }

  // Meta gives the button back as a link with the kind of the button in it.
  function fillsCodeItself(button) {
    const kind = button?.otp_type || /otp_type=(\w+)/.exec(button?.url || "")?.[1];
    return Boolean(kind) && kind.toUpperCase() !== "COPY_CODE";
  }

  // The whole form ----------------------------------------------------------------------------------

  function components() {
    if (isCode()) return codeParts();
    const buttons = Array.from(buttonList.children, row => row.read());
    return [
      ...(headerFormat.value ? [headerPart()] : []),
      textPart("body", {...saved.BODY, type: "BODY"}),
      ...(footer.value ? [{...saved.FOOTER, type: "FOOTER", text: footer.value}] : []),
      ...(buttons.length ? [{...saved.BUTTONS, type: "BUTTONS", buttons}] : []),
      ...others,
    ];
  }

  // Preview -----------------------------------------------------------------------------------------

  const preview = byId("template-preview");
  const MEDIA_SIGNS = {IMAGE: "🖼️", VIDEO: "🎬", GIF: "🎬", DOCUMENT: "📄", LOCATION: "📍"};
  const BUTTON_SIGNS = {QUICK_REPLY: "↩\uFE0E", URL: "↗\uFE0E", PHONE_NUMBER: "📞", VOICE_CALL: "📞", OTP: "⧉", COPY_CODE: "⧉"};
  const TEXT_MARKS = {"*": "strong", "_": "em", "~": "s", "`": "code", "```": "code"};
  const optionText = (list, value) => list.querySelector(`option[value="${value}"]`)?.text || value;

  function element(tag, className, ...content) {
    const result = document.createElement(tag);
    result.className = className;
    result.dir = "auto";
    result.append(...content);
    return result;
  }

  function filled(part, component) {
    const values = examplesOf(part, component);
    return (component.text || "").replace(VARIABLE, (variable, name) => values[name] || variable);
  }

  // The formatting of WhatsApp: *bold*, _italic_, ~strikethrough~, `code`; links are blue.
  function formatted(text) {
    const mark = /https?:\/\/\S+|```([\s\S]+?)```|(?<![\p{L}\p{N}])([*_~`])(?=\S)([^\n]*?\S)\2(?![\p{L}\p{N}])/u;
    const result = [];
    for (let match; (match = mark.exec(text)); text = text.slice(match.index + match[0].length)) {
      const [whole, block, sign, inner] = match;
      result.push(text.slice(0, match.index));
      if (block || sign === "`") result.push(element("code", "", block || inner));
      else if (sign) result.push(element(TEXT_MARKS[sign], "", ...formatted(inner)));
      else result.push(element("span", "wa-link", whole));
    }
    return [...result, text];
  }

  // The same element is shown again at every change of the form: a picture or a video is loaded once.
  const media = new Map();

  function mediaPart(format, place, link, fileName) {
    const label = fileName || optionText(headerFormat, format);
    const sign = () => element("div", "wa-media", MEDIA_SIGNS[format] || "", element("small", "", label));
    if (!["IMAGE", "VIDEO", "GIF"].includes(format) || !/^(https|blob):/.test(link)) return sign();
    const key = [place, format, link].join(" ");
    if (!media.has(key)) {
      const player = element(format === "IMAGE" ? "img" : "video", "wa-media");
      if (format === "IMAGE") player.alt = label;
      else player.controls = player.muted = true;
      player.referrerPolicy = "no-referrer";
      player.onerror = () => {
        media.set(key, sign());
        player.replaceWith(media.get(key));
      };
      player.src = link;
      media.set(key, player);
    }
    return media.get(key);
  }

  function buttonPart(button) {
    const type = typeOf(button);
    const text = button.text || (type === "OTP" ? preview.dataset.copy : optionText(byId("button-row").content, type));
    return element("div", "wa-button", `${BUTTON_SIGNS[type] || ""} ${text}`.trim());
  }

  function message(parts, place, sample = {}) {
    const find = type => parts.find(part => typeOf(part) === type);
    const [header, text, end, list, offer, call] =
      ["HEADER", "BODY", "FOOTER", "BUTTONS", "LIMITED_TIME_OFFER", "CALL_PERMISSION_REQUEST"].map(find);
    const result = element("div", "wa-message");
    if (header?.format === "TEXT") result.append(element("div", "wa-header", filled("header", header)));
    else if (header) result.append(mediaPart(header.format, place, sample.link || header.example?.header_handle?.[0], sample.name));
    if (offer) result.append(element("div", "wa-offer", offer.limited_time_offer?.text || ""));
    if (text) result.append(element("div", "wa-text", ...formatted(filled("body", text) || "…")));
    if (call) result.append(element("div", "wa-offer", byId("other-parts").querySelector('[data-type="CALL_PERMISSION_REQUEST"]').textContent));
    if (end?.text) result.append(element("div", "wa-footer", end.text));
    if (text) {
      const now = new Date().toLocaleTimeString(document.documentElement.lang || "en", {hour: "2-digit", minute: "2-digit"});
      result.append(element("div", "wa-time", now));
    }
    // More than three buttons: WhatsApp shows two and a list with all of them.
    const buttons = (list?.buttons || []).map(buttonPart);
    if (buttons.length <= 3) result.append(...buttons);
    else {
      const more = element("details", "", element("summary", "wa-button", preview.dataset.more), ...buttons.slice(2));
      more.open = Boolean(preview.querySelector("details")?.open);
      result.append(...buttons.slice(0, 2), more);
    }
    return result;
  }

  // WhatsApp writes the texts of a code message itself.
  function codeText(part) {
    const {code, warning, expires} = preview.dataset;
    if (part.type === "BODY") return {...part, text: part.add_security_recommendation ? `${code} ${warning}` : code};
    if (part.type === "FOOTER") return {...part, text: expires.replace("{minutes}", part.code_expiration_minutes)};
    return part;
  }

  let sample = {};

  function showPreview() {
    const chosen = headerFile.files[0];
    const file = chosen && fits(chosen) ? chosen : undefined;
    if (file !== sample.file) {
      if (sample.link) URL.revokeObjectURL(sample.link);
      sample = file ? {file, link: URL.createObjectURL(file), name: file.name} : {};
    }
    const parts = isCode() ? components().map(codeText) : components();
    const cards = parts.find(part => typeOf(part) === "CAROUSEL")?.cards || [];
    preview.replaceChildren(message(parts, "message", sample), ...(cards.length
      ? [element("div", "wa-cards", ...cards.map((card, index) => message(card.components || [], `card ${index}`)))] : []));
  }

  function showCategory() {
    toggle(messageFields, !isCode());
    toggle(codeFields, isCode());
    byId("submit-template").disabled = isCode() && !byId("code-autofill").hidden;
  }

  if (isCode() && source.length) {
    const button = saved.BUTTONS.buttons?.[0];
    byId("code-warning").checked = Boolean(saved.BODY.add_security_recommendation);
    byId("code-minutes").value = saved.FOOTER.code_expiration_minutes || "";
    byId("code-button").value = button?.text || "";
    byId("code-autofill").hidden = !fillsCodeItself(button);
    // Nothing of a code message fits another category.
    for (const type in saved) saved[type] = {};
  }
  select(headerFormat, saved.HEADER.format);
  byId("header-text").value = saved.HEADER.text || "";
  body.value = saved.BODY.text || "";
  footer.value = saved.FOOTER.text || "";
  const named = [saved.HEADER.text, saved.BODY.text].some(text => variables(text || "").some(name => !/^\d+$/.test(name)));
  variableType.value = named ? "names" : "numbers";
  showExamples("header", examplesOf("header", saved.HEADER));
  showExamples("body", examplesOf("body", saved.BODY));
  (saved.BUTTONS.buttons || []).forEach(button => addButton(button));
  byId("other-parts").hidden = !others.length;
  for (const badge of byId("other-parts").querySelectorAll("[data-type]")) {
    badge.hidden = !others.some(part => typeOf(part) === badge.dataset.type);
  }
  showHeader();
  showCategory();
  checkTexts();

  const names = new Intl.DisplayNames([document.documentElement.lang || "en"], {type: "language"});
  for (const option of language.options) option.text = `${names.of(option.value.replace("_", "-"))} (${option.value})`;
  const chosen = language.value;
  language.append(...[...language.options].sort((a, b) => a.text.localeCompare(b.text)));
  language.value = chosen;

  category.addEventListener("change", showCategory);
  headerFormat.addEventListener("change", () => {
    if (headerFile.files[0] && !fits(headerFile.files[0])) headerFile.value = "";
    showHeader();
  });
  headerFile.addEventListener("change", showHeader);
  messageFields.addEventListener("input", checkTexts);
  byId("header-text").addEventListener("input", () => showExamples("header"));
  body.addEventListener("input", () => showExamples("body"));
  byId("add-button").addEventListener("click", () => {
    addButton();
    group();
  });
  variableType.addEventListener("change", convertVariables);
  for (const button of form.querySelectorAll("[data-variable]")) {
    button.addEventListener("click", () => addVariable(button.dataset.variable));
  }
  byId("id_name").addEventListener("input", latinName);
  // After the handlers of the fields: these stand on the whole form.
  for (const event of ["input", "change", "click"]) form.addEventListener(event, showPreview);
  showPreview();
  form.addEventListener("submit", () => {
    hidden.value = JSON.stringify(components());
  });
})();
