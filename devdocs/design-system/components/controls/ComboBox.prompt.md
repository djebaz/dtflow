Drop-down (QComboBox) with a custom popup: dark list, navy selected row, disabledBorder hover, chevron icon.

```jsx
<ComboBox options={["Cross", "Pair"]} />
```

### Native Qt implementation

In Designer, select the standard `form` or `toolbar` variant. If the closed field needs a stable width that fits its labels, reuse `styled_combo_width()` rather than guessing padding or measuring the popup. Expanding fields can use the layout's normal sizing. See the [Qt dropdown sizing contract](../../../architecture/qt-design-tokens.md#dropdown-variants-and-sizing).
