from django.db import models

from django_audit_trail.models import AuditedModel


class Tag(AuditedModel):
    class State:
        name = models.CharField(max_length=100)


class Article(AuditedModel):
    class State:
        title = models.CharField(max_length=200)
        body = models.TextField()

    tags = models.ManyToManyField(Tag, through="ArticleTag", related_name="articles")
    labels = models.ManyToManyField("Label", through="ArticleLabel", related_name="articles")


class ArticleTag(AuditedModel):
    """Audited through model: an anchor-only row per article/tag link."""

    article = models.ForeignKey(Article, on_delete=models.PROTECT, related_name="tag_links")
    tag = models.ForeignKey(Tag, on_delete=models.PROTECT, related_name="article_links")


class Label(models.Model):
    name = models.CharField(max_length=100)


class Shelf(models.Model):
    code = models.CharField(max_length=20, unique=True)


class ArticleLabel(AuditedModel):
    """Audited through model linking the audited Article to the non-audited Label."""

    article = models.ForeignKey(Article, on_delete=models.PROTECT, related_name="label_links")
    label = models.ForeignKey(Label, on_delete=models.PROTECT, related_name="article_links")


class Notebook(AuditedModel):
    class State:
        text = models.TextField()


class Author(AuditedModel):
    class State:
        name = models.CharField(max_length=100)


class Book(AuditedModel):
    class State:
        title = models.CharField(max_length=200)
        author = models.ForeignKey(Author, on_delete=models.PROTECT, null=True)
        owner = models.ForeignKey(Label, on_delete=models.PROTECT, null=True)
        shelf = models.ForeignKey(Shelf, to_field="code", on_delete=models.PROTECT, null=True)
        parent = models.ForeignKey("tests.Book", on_delete=models.PROTECT, null=True)


class IsbnArticle(AuditedModel):
    isbn = models.CharField(max_length=13, unique=True)

    class State:
        title = models.CharField(max_length=200)


ArticleState = Article._state_model
NotebookState = Notebook._state_model
AuthorState = Author._state_model
BookState = Book._state_model
IsbnArticleState = IsbnArticle._state_model
