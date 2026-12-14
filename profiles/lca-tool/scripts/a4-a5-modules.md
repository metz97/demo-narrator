# Bringing A4 and A5 into the LCA tool

## 1. Opening

Hi everyone, thanks for joining.
Please allow me to share my screen.

This sprint the LCA team focused on one big theme: bringing **A4 and A5** into the tool.

As a quick reminder: until now we only showed **A1-A3**, the product stage. That covers raw materials, transport to the factory and manufacturing. **A4** is transport to site and **A5** is construction and installation. Together, **A1 to A5** gives users a much fuller picture of upfront embodied carbon.

Today I'll show how that data reaches the user.

Let's get into it.

---

## 2. Object from library — product tile & "All declared modules" *(#6 – 97481)*

*[go to projects “khalidproject”, go to assessment “Carbon assessment”, and go to section 6.1 Prefabricated Buildings & Units, and add new or Open the add object from library search and search for the happy-path product.]*

Let's start in the library search, where users find products, search “Matrix”

The first thing you'll notice is the label on the product tile. It now says **A1-A5** instead of A1-A3. 

*[Hover over the question-mark icon. The cursor becomes a pointer.]*

Next to the value there's a small question-mark icon. When I hover, the cursor shows it's clickable.

*[Click the icon to open the popover.]*

This is the **"All declared modules"** popover. The header shows how many modules the product declares, in this case three. There's one row per stage, and the **"Total, all modules"** row at the bottom matches the A1-A5 figure on the tile.

*[Close the popover. Point at the variant badge under the title. There is a object besides “Matrix 08 picnic table” with name “Solo™ Matrix acoustic ceilings and rafts”]*

There's also a small layout change. The variant badge, this "+2", has moved from beside the carbon value to **directly under the product title**. That gives us room for more icons there later.

*[Search for the A1-A3-only product and open its popover. There is a object besides “Solo™ Matrix acoustic ceilings and rafts” with name “Elastoflex SA P Grey GR”]*

Now an edge case. This product only declares A1-A3. The label still says A1-A5, for consistency, and the total sums whatever stages are available. In the popover, the missing stages show a **dash**, not a blank and not a zero. We only show **zero** when the EPD actually declares zero. That difference matters for anyone reviewing the data.

---

## 3. Object from library — Add to assessment & Edit object *(#7 – 96608)*

*[Click the happy-path product to open the "Add to assessment" modal.]*

Now let's add this product to the assessment.

At the top of the modal, the product summary shows **Total carbon**, the sum of all declared stages, where it used to show A1-A3 only. The same breakdown popover is available here, because it's the same shared component we just saw on the tile.

*[Enter a quantity and scroll to the Calculation section.]*

The Calculation section has changed the most. Before, there was one A1-A3 line. Now there's **one row per declared stage**: stage value times quantity equals result. So you can see exactly where each number comes from.

We show three rows by default. If a product declares more stages, the rest sit behind a **"+N rows"** control so the modal stays compact. Underneath is the **Sum total**, which matches the Total carbon in the header.

*[Save, then open the same object in Edit.]*

The **Edit object** modal works the same way, so users get a consistent experience whether they're adding or editing.

---

## 4. Simple assembly — A4/A5 fields & calculation *(#8 – 96609)*

*[Open "Add simple assembly".]*

Next, simple assemblies. This is the form a user fills in when they enter their own values instead of picking from the library.

We made two changes to the form.

First, **Unit** is now a single shared field. You enter it once and it applies to A1-A3, A4 and A5. It sits under the title, so you choose the unit before entering any values.

Second, below A1-A3 there are two new fields: **A4** and **A5**, both in kg CO2e.

*[Fill in A1-A3, A4, A5 and a quantity.]*

Now look at the calculation. By default it's **collapsed** and shows a single **A1-A5** total.

*[Click "View details".]*

When I click **View details**, it expands to show one row per stage: value per unit, times quantity, equals result.

*[Click "Hide details".]*

**Hide details** collapses it again. All of this also works in the **Edit simple assembly** form.

---

## 5. Layered assembly — Build step, totals & column picker *(#9 – 96610)*

*[Open an existing layered assembly in Edit, on the "Build your layered assembly" step.]*

Now layered assemblies, which are built up from a stack of layers.

At the top there's a new **summary card** showing **Total thickness** and the **A1-A5 total** side by side. The A1-A5 total adds up A1-A3, A4 and A5 across every layer. It uses the same question-mark icon and declared-modules breakdown we've seen throughout.

*[Click the gear icon at the end of the table header.]*

This next part I'm particularly happy with. Showing A1-A3, A4, A5 and totals as columns all at once gets wide very quickly. So there's now a **gear icon** at the end of the table header.

Clicking it opens **"Select columns to display"**, with a toggle for each stage. By default only **A1-A3** is on, so the table looks just like it did before.

*[Toggle A4 on, then A5. Columns appear immediately.]*

When I turn on A4 and A5, the columns appear straight away. There's no save button and no need to close the panel.

*[Click "Add layered item" to open the picker.]*

Now if I go to **Add layered item**, the search table **remembers the same column choice**. The setting is shared between the tables, so you only set it once. The A4 and A5 columns sit right after A1-A3 and before the Add button.

*[Open the gear again and click "Reset".]*

And **Reset** takes you back to the default, A1-A3 only.

We built this column picker as a **reusable component**. You'll see it again in composite assemblies, and later in the carbon assessment table.

---

## 6. Layered assembly — Details step, overrides *(#10 – 96611)*

*[Continue to the "Layered assembly details" step.]*

On the details step we've added **A4** and **A5** fields under A1-A3. Unit stays a single shared field, the same as in a simple assembly.

The main thing here is **override**. Each of the three fields has its **own Override checkbox**.

*[Leave A1-A3 and A5 unchecked, check Override on A4 and type a value.]*

When Override is unchecked, the field is read-only and filled in automatically from the totals we just calculated in the build step. When I tick Override on **A4 only**, just A4 becomes editable. A1-A3 and A5 keep their calculated values. Each stage is independent, so you can override one without affecting the others.

*[Scroll to the calculation and toggle View details / Hide details.]*

The calculation uses the same collapsed **A1-A5** total with **View details** and **Hide details** as the simple assembly. This works in both Add and Edit.

---

## 7. Composite assembly — Build step *(#11 – 96612)*

*[Open an existing composite assembly in Edit, on the "Build your composite assembly" step.]*

Composite assemblies are a bit more complex, because each stage has **two units**: per cubic metre and per kilogram.

At the top there are now **two Total carbon fields**, one per m³ and one per kg, each with its own info icon. Each total covers the stages currently enabled, and the two units are calculated separately.

*[Click one of the info icons.]*

Before, the calculation was one long inline formula that was quite hard to read. That's been replaced with the **same combined calculation component** used elsewhere. There's one row per stage per unit.

*[Click the gear icon and toggle A4 on.]*

The **column picker** is the same reusable component as before, with one difference for composites. Turning a stage on shows **both** of its unit columns together. The headers are grouped by stage.

*[Open "Add composite item".]*

As with layered assemblies, the **Add composite item** picker shares the same column setting.

---

## 8. Composite assembly — Details step, overrides *(#12 – 96613)*

*[Continue to the "Composite assembly details" step.]*

On the composite details step there are new **A4** and **A5** fields, each with its own Override checkbox. They behave just like the layered ones.

The difference is that, because composites have two units, **each stage has its own Unit dropdown** rather than one shared unit. That matches how A1-A3 already worked on this page.

*[Tick Override on A5 only and edit it.]*

Override works the same way. Unchecked fields are filled in from the build step for the selected unit. Ticking Override on one stage makes only that stage editable.

The calculation underneath is the combined component again: one row per stage per unit.

---


## 9. Copy & paste an object *(#14 – 96636)*

Finally, copy and paste. Users can already copy whole carbon assessments and individual objects. We've made sure A4 and A5 come along correctly.

I'll copy the individual objects.

*[pick the existing title “composite demo” at section 6.1 Prefabricated Buildings & Units then copy that object to the same project and same section]*

In the copy:
- Every object's **A4 and A5 values** came across along with A1-A3.

---

## 10. Wrap-up

So that's A4 and A5 across the whole user journey.

Thanks to the team for the bulk of this work. I'm happy to take any questions or go back and show anything again.
