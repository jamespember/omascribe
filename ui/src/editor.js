import { Editor } from "@tiptap/core";
import { Markdown } from "@tiptap/markdown";
import StarterKit from "@tiptap/starter-kit";
import { TaskItem, TaskList } from "@tiptap/extension-list";
import { Placeholder } from "@tiptap/extensions";

export function createEditor({ element, markdown, placeholder = "", label, onChange }) {
  return new Editor({
    element,
    content: markdown,
    contentType: "markdown",
    injectCSS: false,
    extensions: [
      StarterKit.configure({ link: { openOnClick: false } }),
      TaskList,
      TaskItem.configure({ nested: true }),
      Markdown,
      Placeholder.configure({ placeholder }),
    ],
    editorProps: {
      attributes: { class: "prose", role: "textbox", "aria-multiline": "true", "aria-label": label },
    },
    onUpdate: () => onChange?.(),
  });
}

/**
 * The text as Markdown, without needless backslashes. The serializer escapes
 * every character that could mean something, so "~20%" and Obsidian's
 * [[links]] would come out changed. An escape is dropped when the text reads
 * back the same without it.
 */
export function toMarkdown(editor) {
  let markdown = editor.getMarkdown();
  if (!markdown.includes("\\")) return markdown;
  const read = (text) => JSON.stringify(editor.markdown.parse(text));
  const meaning = read(markdown);
  const attempts = [
    [/\\\[\\\[([^\[\]\n]+?)\\\]\\\]/g, (_, target) => `[[${target.replace(/\\([_*|~])/g, "$1")}]]`],
    [/\\([\[\]])/g, "$1"],
    [/\\~/g, "~"],
    [/\\_/g, "_"],
    [/\\\*/g, "*"],
  ];
  for (const [pattern, replacement] of attempts) {
    const simpler = markdown.replace(pattern, replacement);
    if (simpler !== markdown && read(simpler) === meaning) markdown = simpler;
  }
  return markdown;
}

/**
 * Whether the editor can write this text back without losing anything.
 * Tables, HTML or Obsidian links it doesn't know would vanish or change on
 * the first save, so a note with those is shown but not edited here. Spacing
 * and the choice of bullet or emphasis mark are allowed to differ.
 */
export function keepsEverything(editor, markdown) {
  const plain = (text) => text
    .replace(/^(\s*)[*+](?=\s)/gm, "$1-")
    .replace(/^\s*([*_-])(\s*\1){2,}\s*$/gm, "---")
    .replace(/_/g, "*")
    .replace(/\s+/g, "");
  return plain(toMarkdown(editor)) === plain(markdown);
}
