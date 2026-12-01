from django.core.management.base import BaseCommand

from masiscam.models import Documento
from masiscam.services import encolar_drive
from masiscam.tasks import MENSAJE_CUOTA_DRIVE, sincronizar_documento


class Command(BaseCommand):
    help = ("Reencola, de forma controlada, los documentos que quedaron pendientes por cuota de Drive (403 storageQuotaExceeded). "
            "No borra ni modifica archivos de Drive ni los PDFs locales; úselo cuando se haya liberado espacio.")

    def add_arguments(self, parser):
        parser.add_argument("--limite", type=int, default=20, help="Máximo de documentos a reencolar (por defecto 20).")
        parser.add_argument("--simular", action="store_true", help="Solo lista cuántos documentos se reencolarían.")

    def handle(self, *args, **options):
        pendientes = Documento.objects.filter(estado_sincronizacion=Documento.Sincronizacion.PENDIENTE,
                                              error_sincronizacion=MENSAJE_CUOTA_DRIVE).order_by("pk")
        ids = list(pendientes.values_list("pk", flat=True)[:max(options["limite"], 0)])
        if options["simular"]:
            self.stdout.write(f"Se reencolarían {len(ids)} documento(s) de {pendientes.count()} pendientes por cuota.")
            return
        encolados = sum(1 for pk in ids if encolar_drive(sincronizar_documento, pk))
        self.stdout.write(self.style.SUCCESS(f"Reencolados {encolados} de {len(ids)} documento(s). "
                                             "Si la cuota sigue agotada volverán a quedar pendientes sin reintentos inmediatos."))
