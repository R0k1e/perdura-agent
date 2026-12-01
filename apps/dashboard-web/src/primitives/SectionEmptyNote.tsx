import { Row } from "@/primitives/StyleUtilities";
/**
 * One sentence stating that a section which already carries its own heading
 * has nothing to show — never a surface with nothing on it. `SurfaceEmptyState`
 * fills a container that has no heading of its own, centered around an icon
 * and a title; this note carries neither. It reads as one more line inside a
 * section whose own heading already said what the section is, so an icon and
 * a card here would make the absence louder than the section around it.
 */
export function SectionEmptyNote({ statement }: { statement: string }) {
  return (
    <Row as="p" align="baseline" gap="normal" wrap="wrap" className="section-empty-note">
      <span>{statement}</span>
    </Row>
  );
}
