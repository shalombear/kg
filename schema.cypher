CREATE CONSTRAINT article_path_unique IF NOT EXISTS
FOR (a:Article)
REQUIRE a.path IS UNIQUE;