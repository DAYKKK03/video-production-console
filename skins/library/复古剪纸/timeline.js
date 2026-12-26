window.TL = {
  duration: 6,
  title: "把点子做成短片",
  emphasis: ["选题", "成片"],
  highlights: [{text: "选题", role: "A"}, {text: "成片", role: "B"}],
  shots: [
    {id: 1, start: 0, end: 3, title: "从一个选题开始", keywords: ["选题"]},
    {id: 2, start: 3, end: 6, title: "用声音和画面交付成片", keywords: ["成片"]}
  ],
  cues: [
    {id: 1, start: 0, end: 3, show: 0, hide: 3, text: "从一个选题开始"},
    {id: 2, start: 3, end: 6, show: 3, hide: 6, text: "用声音和画面交付成片"}
  ],
  marks: {选题: {start: 1}, 成片: {start: 4}},
  mark(name) { return this.marks[name]?.start ?? 0; },
  cueAt(t) { return this.cues.find(cue => t >= cue.show && t < cue.hide); }
};
