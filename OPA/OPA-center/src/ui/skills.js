"use strict";

// Keep every entry separate. Commas and line breaks are valid skill content.
const profileSkills = (() => {
  const readers = new WeakMap();

  const guidance = {
    name: ["助手能做什么","企业续贷咨询"],
    id: ["同一张名片内不能重复","loan-renewal"],
    description: ["说明能解决的问题","解答续贷条件和办理流程"],
    tags: ["每项填写一个关键词","续贷"],
    examples: ["用户可以这样提问","续贷需要准备哪些材料？"],
    inputModes: ["助手能接收的格式","text/plain"],
    outputModes: ["助手能返回的格式","text/plain"]
  };
  function textField(parent, name, label, initial) {
    const [hint,example] = guidance[name];
    const control = field(parent, "skill-" + name, label, initial, {
      kind: ["description","examples"].includes(name) ? "textarea" : "input",
      hint, placeholder:"例如 " + example, required:name === "name" || name === "id"
    });
    // Browsers normalise line endings. A save of unrelated profile fields
    // must leave the original string (including CRLF) unchanged.
    const displayed = control.value;
    readers.set(control, () => control.value === displayed ? initial : control.value);
    return control;
  }

  function list(parent, name, title, entries, editable) {
    const block = node("div",null,"skill-list");
    const items = node("div",null,"skill-values");
    function append(value) {
      const row = node("div",null,"skill-value");
      const control = textField(row,name,title,value);
      if (editable) row.append(action("移除" + title, () => row.remove(),"plain danger"));
      items.append(row);
      return control;
    }
    for (const entry of entries ?? []) append(entry);
    block.append(items);
    if (editable) block.append(action("＋ 添加" + title, () => append("").focus()));
    parent.append(block);
    return () => {
      const values = [...items.querySelectorAll("input,textarea")].map(control => readers.get(control)());
      return values.length || entries !== undefined ? values : undefined;
    };
  }

  function mount(parent, skills, editable) {
    const section = node("section",null,"skill-editor");
    const heading = node("div",null,"between"), title = node("h3","技能");
    const rows = node("div");
    rows.id = "skill-rows";
    const count = () => {
      title.textContent = rows.childElementCount ? "技能 · " + rows.childElementCount : "技能";
      if (!rows.childElementCount) title.append(node("small",editable ? "选填，可稍后补充" : "暂未添加"));
    };
    function add(skill, fresh = false) {
      const row = node("details",null,"skill-entry");
      const summary = node("summary",skill.name || "新技能");
      const body = node("div",null,"skill-body");
      const pair = node("div",null,"skill-pair");
      const name = textField(pair,"name","技能名称",skill.name);
      const id = textField(pair,"id","技能标识",skill.id);
      name.oninput = () => { summary.textContent = name.value || "新技能"; };
      body.append(pair);
      const desc = textField(body,"description","技能说明",skill.description);
      const tags = list(body,"tags","标签",skill.tags,editable);
      const extra = node("details",null,"skill-extra");
      extra.append(node("summary","示例与输入输出格式"));
      const examples = list(extra,"examples","示例",skill.examples,editable);
      const inputModes = list(extra,"inputModes","输入格式",skill.inputModes,editable);
      const outputModes = list(extra,"outputModes","输出格式",skill.outputModes,editable);
      if (editable || extra.querySelector("input,textarea")) body.append(extra);
      if (editable) body.append(action("移除技能", () => { row.remove(); count(); },"plain danger"));
      row.append(summary,body);
      rows.append(row);
      readers.set(row, seen => {
        const read = control => readers.get(control)();
        const key = read(id);
        if (!key.trim() || !read(name).trim() || seen.has(key)) {
          row.open = true;
          (!read(name).trim() ? name : id).focus();
          throw new Error(seen.has(key) ? "技能标识重复，请为每项技能设置不同的标识。" : "请填写技能名称和技能标识。");
        }
        seen.add(key);
        // Preserve property order for the editor's changed-field comparison,
        // including the distinction between omitted lists and explicit [].
        return {...skill, id:key, name:read(name), description:read(desc), tags:tags(),
          examples:examples(), inputModes:inputModes(), outputModes:outputModes()};
      });
      if (fresh) {
        row.open = true;
        name.focus();
        count();
      }
    }
    heading.append(title);
    if (editable) heading.append(action("添加技能", () => add({name:"",id:"",description:"",tags:[]},true),"secondary"));
    section.append(heading,rows);
    parent.append(section);
    for (const skill of skills) add(skill);
    count();
  }

  function read() {
    const seen = new Set();
    return [...byId("skill-rows").children].map(row => readers.get(row)(seen));
  }
  return {mount,read};
})();
