CREATE TABLE IF NOT EXISTS melnitsa.presets (
    name text PRIMARY KEY,
    config jsonb NOT NULL CHECK (jsonb_typeof(config) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS melnitsa.simulation_segments (
    series_id uuid NOT NULL,
    segment_no integer NOT NULL CHECK (segment_no > 0),
    mill text NOT NULL,
    segment jsonb NOT NULL CHECK (jsonb_typeof(segment) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (series_id, segment_no)
);
CREATE TABLE IF NOT EXISTS melnitsa.production_journals (
    digest text PRIMARY KEY,
    mill text NOT NULL,
    source text NOT NULL,
    rows jsonb NOT NULL CHECK (jsonb_typeof(rows) = 'array'),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS melnitsa.workbooks (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    archive text NOT NULL,
    entry text NOT NULL,
    digest text NOT NULL,
    content bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (archive, entry, digest)
);
CREATE TABLE IF NOT EXISTS melnitsa.workbook_sheets (
    workbook_id bigint NOT NULL REFERENCES melnitsa.workbooks(id) ON DELETE CASCADE,
    position integer NOT NULL,
    title text NOT NULL,
    visibility text NOT NULL,
    row_count integer NOT NULL CHECK (row_count >= 0),
    column_count integer NOT NULL CHECK (column_count >= 0),
    rows jsonb NOT NULL CHECK (jsonb_typeof(rows) = 'array'),
    PRIMARY KEY (workbook_id, position)
);
CREATE TABLE IF NOT EXISTS melnitsa.component_presets (
    kind text NOT NULL CHECK (kind IN ('clinker', 'media')),
    name text NOT NULL,
    data jsonb NOT NULL CHECK (jsonb_typeof(data) = 'object'),
    workbook_id bigint NOT NULL,
    sheet_position integer NOT NULL,
    ranges text[] NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, name),
    FOREIGN KEY (workbook_id, sheet_position) REFERENCES melnitsa.workbook_sheets(workbook_id, position)
);
