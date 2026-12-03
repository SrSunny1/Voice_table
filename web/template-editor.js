export function setupTemplateEditor({fieldTypes, save, use, remove, onError}) {
  const dialog = document.getElementById("template-dialog");
  const form = document.getElementById("template-form");
  const title = document.getElementById("template-name");
  const fields = document.getElementById("template-fields");
  const add = document.getElementById("add-field");
  const cancel = document.getElementById("cancel-template");
  const submit = document.getElementById("save-template");
  const error = document.getElementById("template-error");
  const deleteButton = document.getElementById("delete-template");
  const confirmation = document.getElementById("delete-template-dialog");
  const keep = document.getElementById("keep-template");
  const confirmDelete = document.getElementById("confirm-delete-template");
  let original = null;
  let saving = false;

  function setBusy(busy) {
    saving = busy;
    for (const button of [submit, cancel, deleteButton, keep, confirmDelete]) button.disabled = busy;
  }

  function labeled(text, input) {
    const label = document.createElement("label");
    label.append(text, input);
    return label;
  }

  function refreshActions() {
    const rows = Array.from(fields.children);
    rows.forEach((row, i) => {
      row.setAttribute("aria-label", "第 " + (i + 1) + " 个字段");
      row.querySelector(".up").disabled = i === 0;
      row.querySelector(".down").disabled = i === rows.length - 1;
      row.querySelector(".remove").disabled = rows.length === 1;
    });
    add.disabled = rows.length >= 50;
  }

  function appendField(field = {label:"", type:"text", required:true}) {
    const row = document.createElement("div");
    row.className = "template-field";
    row.setAttribute("role", "group");
    if (field.id) row.dataset.id = field.id;
    const name = document.createElement("input");
    name.className = "field-name"; name.required = true; name.maxLength = 40;
    name.placeholder = "例如：会议主题"; name.value = field.label;
    const type = document.createElement("select");
    for (const [id, label] of Object.entries(fieldTypes)) type.add(new Option(label, id));
    type.value = field.type;
    const required = document.createElement("input");
    required.type = "checkbox"; required.checked = field.required;
    const requiredLabel = document.createElement("label");
    requiredLabel.className = "required-toggle"; requiredLabel.append(required, "必填");
    const actions = document.createElement("div");
    actions.className = "field-actions";
    function button(text, cls, fn) {
      const b = document.createElement("button");
      b.type = "button"; b.textContent = text; b.className = cls;
      b.onclick = () => { fn(); refreshActions(); };
      actions.append(b);
    }
    button("上移", "up", () => fields.insertBefore(row, row.previousElementSibling));
    button("下移", "down", () => fields.insertBefore(row.nextElementSibling, row));
    button("移除", "remove", () => {
      const next = row.nextElementSibling || row.previousElementSibling;
      row.remove();
      next?.querySelector("input").focus();
    });
    row.append(labeled("字段名称", name), labeled("类型", type), requiredLabel, actions);
    fields.append(row); refreshActions();
    return name;
  }

  add.onclick = () => appendField().focus();
  cancel.onclick = () => dialog.close();
  dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
  deleteButton.onclick = () => {
    document.getElementById("delete-template-description").textContent =
      "删除“" + original.title + "”？模板将从“我的模板”移除，已有草稿和历史记录会保留。";
    confirmation.showModal();
    keep.focus();
  };
  keep.onclick = () => confirmation.close();
  confirmation.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
  confirmDelete.onclick = async () => {
    if (saving || !original) return;
    setBusy(true);
    error.textContent = "";
    try {
      await remove(original);
      confirmation.close();
      dialog.close();
      document.getElementById("modes").focus();
    } catch (e) {
      confirmation.close();
      error.textContent = e.message;
    } finally { setBusy(false); }
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (saving) return;
    const rows = Array.from(fields.children, row => ({
      ...(row.dataset.id ? {id:row.dataset.id} : {}),
      label:row.querySelector(".field-name").value.trim(),
      type:row.querySelector("select").value,
      required:row.querySelector('[type="checkbox"]').checked
    }));
    setBusy(true); error.textContent = "";
    try {
      const template = await save(original, {title:title.value.trim(), fields:rows});
      dialog.close();
      try { await use(template); }
      catch (e) { onError("模板已保存，可在“表单类型”的“我的模板”中打开。" + e.message); }
    } catch (e) {
      error.textContent = e.message;
    } finally { setBusy(false); }
  };

  return function open(template = null) {
    original = template;
    deleteButton.hidden = !template?.custom;
    document.getElementById("template-heading").textContent = template ? "编辑自定义模板" : "自定义模板";
    document.getElementById("template-version-note").hidden = !template;
    title.value = template?.title || "";
    error.textContent = ""; fields.replaceChildren();
    if (template) template.fields.forEach(appendField);
    else appendField();
    dialog.showModal();
    title.focus();
  };
}
