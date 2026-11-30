from django.db import models

from django_audit_trail.models import AuditedModel


class Article(AuditedModel):
    class State:
        title = models.CharField(max_length=200)
        body = models.TextField()


class Notebook(AuditedModel):
    class State:
        text = models.TextField()


class IsbnArticle(AuditedModel):
    isbn = models.CharField(max_length=13, unique=True)

    class State:
        title = models.CharField(max_length=200)


ArticleState = Article._state_model
NotebookState = Notebook._state_model
IsbnArticleState = IsbnArticle._state_model
