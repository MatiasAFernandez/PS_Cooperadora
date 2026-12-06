from django import template

from documentos.policy import limite_archivo

register = template.Library()
register.simple_tag(limite_archivo)
