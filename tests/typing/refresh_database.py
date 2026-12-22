"""Type-checked by Pyright in CI, never run: TestCase and RefreshDatabase agree, and seed() stays a method."""

from venom.testing import DatabaseMigrations, RefreshDatabase, TestCase


class PostTest(TestCase, RefreshDatabase):
    shouldSeed = True

    def test_posts(this) -> None:
        this.seed("PostSeeder").assertGuest()


class MixinFirst(RefreshDatabase, TestCase):
    pass


class MigrationsTest(TestCase, DatabaseMigrations):
    pass
