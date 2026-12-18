ALTER TABLE notes ADD COLUMN attachment_filename VARCHAR(255) DEFAULT '';
ALTER TABLE notes ADD COLUMN attachment_stored_filename VARCHAR(255) DEFAULT '';
ALTER TABLE notes ADD COLUMN recipient_divisions TEXT DEFAULT '';
