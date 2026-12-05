# Tactile graphics and braille standards used by this service

Every rule below is applied automatically, either by the layout engine (exact measurements) or in the
instructions Claude follows when it plans a page (what to keep, how to show it). Section numbers refer to
the source documents listed at the end.

## Braille
- Cell size and spacing: Library of Congress NLS Specification 800 (dot pitch 2.34 mm, cell pitch 6.22 mm,
  line pitch 10.16 mm). Dots are drawn 20% smaller on swell paper because the paper spreads them.
- Braille codes: UEB (contracted and uncontracted), Nemeth in UEB contexts, and about 60 liblouis tables.
- Numeric indicator left off plain numbers on number lines, multi-quadrant coordinate graphs, clocks,
  rulers, protractors and thermometers (BANA TG Unit 6 chart; 6.5.1.1, 6.6.2, 6.9.1, 6.10.1).
- Titles are centred headings (TG 5.3.1).

## Layout (engine: app/convert.py, engine/tactile.py, engine/textures.py)
- Graphic at the left margin, not centred (TG 2.7).
- Numbered diagrams one below the other; lettered answer choices and clocks may sit side by side
  (TG 5.1.4, 5.1.5, 6.1.1.2).
- Key before the graphic: under the title when it fits, otherwise on its own page just before the graphic
  (TG 5.8.3). Starts with "Key:" inside UEB transcriber's note indicators (5.8.4.1).
- Key order: area textures, line styles, point symbols, then letter keys in alphabetical order (5.7.1, 5.8.4).
  Texture samples 1 x 1/2 inch, line samples 1 inch, point samples in cells 1-4, explanations in cell 6
  (3.4.3.14, 5.9, 5.14.6).
- Letter keys: 2 letters, starting with the item's first letter, one letter with dot 3 or dot 6, never
  aa/ac/cc/ca, no grade 1 indicator; the same item always gets the same key; numeric keys for items with no
  English letters (5.8.1, 5.8.2.5, 7.3.9).
- Labels: full words first, placed 3-6 mm from the item (3.4.3.12, 5.10.5); otherwise on a straight lead
  line 20-37 mm long that touches the item and stops 3 mm from the braille, drawn as the weakest line
  (3.4.3.5, 3.4.3.6); keyed only as a last resort (2.17, 5.10.2).
- Braille is at least 1/8 inch (3 mm) from every line and texture (2.11, 3.4.3.13); checked on every page.

## Lines, points, areas
- Line strengths: plotted data lines strongest (2.1 mm), outlines and axes (1.5 mm), details and tick marks
  (1.0 mm), grid lines weakest (0.8 mm), lead lines weaker still (Appendix F; 3.4.3.8, 6.6.4.4, 6.6.4.6).
- Line styles: solid, dashed (7 mm dashes, 3.5 mm gaps) and dotted (3.4.3.3); at most 5 per figure (3 for
  young children) (3.2.2, 11.4.2).
- Arrowheads: solid isosceles head with 41 degrees between its long sides, or an open equilateral head with
  the shaft stopping 3 mm short, used for chemical arrows (3.4.3.7; Chemistry 10.4.3).
- Point symbols: filled circle, open circle, square, triangle; 6 mm when more than one kind must be told
  apart (3.4.3.11), with 3 mm of blank space cut around them unless points are clustered (6.6.2.2,
  6.6.5.7, 6.11.1.4).
- Crowded graph axes show every other number, keeping 0 (TG 6.6.1.3); on maps, states, provinces and
  countries use the standard keys of TG Appendix C (app/bana_map_keys.json).
- Last resort, so no label is ever lost: a key sits on its spot over lines with a blank break cut around it
  (TG 8.5.10, 2.11); the customer is told to check it on the proof.
- Area textures: at most 5 per figure (3 for artwork and young children), strongly different textures next to
  each other, smallest area 1/4 square inch, blank break between textures and lines (3.2.2, 3.4.3.1, 2.11).

## What Claude is told to do (app/ai.py, SYSTEM)
- Purpose first: keep what the reader needs, drop decoration, frames and color unless color is asked about
  (TG 2.5, 2.6, 3.2; DIAGRAM "Context is key").
- Graphs: axes, grids, plotted lines, labels and points per TG 6.6; number lines per 6.5.1; line plots,
  box plots, circle graphs, spinners, clocks, thermometers, rulers and protractors per Unit 6; Venn diagrams
  6.12; nets 6.11.3; 3-D to 2-D with hidden lines dashed 2.10, 6.11.2.
- Chemistry: bonds drawn at their printed angles, ring labels outside the ring, open arrowheads for chemical
  arrows, electron dots never as tactile dots (BANA Chemical Notation 2023, Section 10).
- Circuits: straight right-angle wires, simplified large components with 6 mm between parts, + and - on
  batteries, hollow junction dots, every component labelled (NYU ITP tactile schematics research).
- Maps: north arrow, consistent land and water, cities as points, roads and rivers as line styles
  (TG Units 7 and 8).
- Young children: at most 3 of each symbol type, solid simple shapes, full words (TG Unit 11).
- Tests: never remove distractors or answer choices (TG 7.2.5); a picture whose description would give
  away an answer is drawn, not described (TG 1.6).
- Descriptions follow the DIAGRAM Center / NCAM image description guidelines: present tense, objective,
  general to specific, the page's own terms; graphs state the type, axes, ranges and data.

## Customers
- Orientation (TG 2.23): instead of asking customers to cut off the top right corner, every page carries a
  raised right triangle filling that corner (9 mm legs, 6.5 mm in from the edges), the same cue by touch.
- Drawings meant to be measured get a transcriber's note that they are not at print size (TG 3.5.2).

## Sources
- BANA, Guidelines and Standards for Tactile Graphics, 2022 (TG):
  https://www.brailleauthority.org/sites/default/files/tg/Tactile%20Graphics%20Standards%20and%20Guidelines%202022_a11y.pdf
- BANA, Chemical Notation Using the Nemeth Braille Code, 2023:
  https://www.brailleauthority.org/sites/default/files/chemistry/Chemical%20Notation%20Using%20the%20Nemeth%20Braille%20Code%202023.pdf
- BANA, Size and Spacing of Braille Characters (quotes NLS Specification 800):
  https://www.brailleauthority.org/size-and-spacing-braille-characters
- DIAGRAM Center and NCAM, Image Description Guidelines: http://diagramcenter.org/table-of-contents-2.html
- L. Race, Designing Tactile Schematics (NYU ITP, 2019), summarised in IEEE Spectrum:
  https://spectrum.ieee.org/you-dont-need-sight-to-read-these-electronic-schematics
