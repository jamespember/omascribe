import { Editor } from "@tiptap/core";
import { Markdown } from "@tiptap/markdown";
import StarterKit from "@tiptap/starter-kit";
import { TaskItem, TaskList } from "@tiptap/extension-list";
import { Placeholder } from "@tiptap/extensions";

/** A Markdown editor, or with editable: false the same rendering to read. */
export function createEditor({ element, markdown, editable = true, placeholder = "", label, onChange }) {
  return new Editor({
    element,
    editable,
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
      attributes: editable
        ? { class: "prose", role: "textbox", "aria-multiline": "true", "aria-label": label }
        : { class: "prose" },
    },
    onUpdate: () => onChange?.(),
  });
}
