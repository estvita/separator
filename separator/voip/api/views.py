from rest_framework.viewsets import GenericViewSet
from rest_framework.response import Response
from rest_framework.decorators import action
from django.shortcuts import get_object_or_404
from separator.waba.models import Phone

class ExtViewSet(GenericViewSet):
    @action(detail=False, methods=['get'])
    def check_status(self, request):
        if not request.user.is_staff:
            return Response({"error": "permission denied"}, status=403)

        phone = request.GET.get('phone')
        if not phone:
            return Response({"error": "phone is required."}, status=400)
        phone_obj = get_object_or_404(Phone, phone=phone)
        if not phone_obj.sip_extensions or phone_obj.calling == "disabled":
            return Response({"error": "disabled"}, status=404)
        if phone_obj.calls_expired():
            return Response({"error": "payment required"}, status=402)
        return Response("success")
