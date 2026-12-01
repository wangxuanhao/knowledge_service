-- Split UTF-8 text once so long source records do not rescan the prefix for every pair.
-- Keep the same distinct adjacent character pairs used by the existing GIN index.
CREATE OR REPLACE FUNCTION public.qa_text_bigrams(value text)
RETURNS text[]
LANGUAGE sql
IMMUTABLE PARALLEL SAFE
AS $function$
    SELECT COALESCE(array_agg(DISTINCT pair), ARRAY[]::text[])
    FROM (
        SELECT character || lead(character) OVER (ORDER BY ordinal) AS pair
        FROM unnest(string_to_array(value, NULL)) WITH ORDINALITY AS parts(character, ordinal)
    ) AS adjacent
    WHERE pair IS NOT NULL
$function$;
