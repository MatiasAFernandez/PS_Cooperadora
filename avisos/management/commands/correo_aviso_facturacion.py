from avisos.management.correo_aviso import ComandoCorreoAviso
from comunes.models import Circuito


class Command(ComandoCorreoAviso):
    help = "Consulta, reintenta o concilia intenciones de correo para una solicitud de facturación."
    circuito = Circuito.FACTURACION
    nombre_circuito = "facturación"
