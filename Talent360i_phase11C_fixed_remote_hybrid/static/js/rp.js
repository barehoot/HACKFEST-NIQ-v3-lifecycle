// Capability Resource Planning: the "Add a role" skill rows and picking the AI consult's skills into them.
(function () {
  "use strict";
  var rows = document.getElementById("rp-skillrows");
  var addBtn = document.getElementById("rp-add-row");
  var MAX_ROWS = 40;

  function nextIndex() {
    var max = -1;
    rows.querySelectorAll("input[name^='skill_']").forEach(function (el) {
      var n = parseInt(el.name.slice(6), 10);
      if (n > max) max = n;
    });
    return max + 1;
  }

  function addRow(skill, level, must) {
    var n = nextIndex();
    if (n >= MAX_ROWS) return null;
    var row = document.createElement("div");
    row.className = "rp-skillrow";
    var name = document.createElement("input");
    name.name = "skill_" + n; name.maxLength = 100; name.placeholder = "Skill"; name.value = skill || "";
    var sel = document.createElement("select");
    sel.name = "level_" + n;
    for (var l = 1; l <= 5; l++) {
      var o = document.createElement("option");
      o.value = String(l); o.textContent = "L" + l + "+";
      if (l === (level || 3)) o.selected = true;
      sel.appendChild(o);
    }
    var lab = document.createElement("label");
    lab.className = "check";
    var cb = document.createElement("input");
    cb.type = "checkbox"; cb.name = "must_" + n; cb.value = "1"; cb.checked = !!must;
    lab.appendChild(cb); lab.appendChild(document.createTextNode(" must-have"));
    var del = document.createElement("button");
    del.type = "button"; del.className = "rp-row-del"; del.setAttribute("aria-label", "Remove row"); del.textContent = "×";
    row.appendChild(name); row.appendChild(sel); row.appendChild(lab); row.appendChild(del);
    rows.appendChild(row);
    return row;
  }

  if (rows) {
    rows.addEventListener("click", function (e) {
      if (e.target.classList.contains("rp-row-del")) {
        var row = e.target.closest(".rp-skillrow");
        if (rows.children.length > 1) row.remove();
        else row.querySelector("input[name^='skill_']").value = "";
      }
    });
    if (addBtn) addBtn.addEventListener("click", function () { var r = addRow(); if (r) r.querySelector("input").focus(); });
  }

  var use = document.getElementById("rp-ai-use");
  if (use && rows) {
    use.addEventListener("click", function () {
      var existing = {};
      rows.querySelectorAll("input[name^='skill_']").forEach(function (el) {
        if (el.value.trim()) existing[el.value.trim().toLowerCase()] = true;
        else el.closest(".rp-skillrow").remove();
      });
      var comps = {};
      document.querySelectorAll(".rp-ai-pick:checked").forEach(function (cb) {
        var skill = cb.dataset.skill;
        if (!existing[skill.toLowerCase()]) addRow(skill, parseInt(cb.dataset.level, 10) || 3, cb.dataset.must === "1");
        if (cb.dataset.comp) comps[cb.dataset.comp] = true;
      });
      if (!rows.children.length) addRow();
      Object.keys(comps).forEach(function (cid) {
        var sel = document.querySelector("select[data-comp='" + cid + "']");
        if (sel && !sel.value) sel.value = "3";
      });
      var form = document.getElementById("rp-demand-form");
      form.scrollIntoView({ behavior: "smooth", block: "start" });
      var title = form.querySelector("input[name='title']");
      if (title) setTimeout(function () { title.focus(); }, 300);
    });
  }

  document.querySelectorAll("button[data-busy]").forEach(function (b) {
    b.form && b.form.addEventListener("submit", function () { b.disabled = true; b.textContent = b.dataset.busy; });
  });
})();
