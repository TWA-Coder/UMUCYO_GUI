from django.shortcuts import render, redirect
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.views.generic import ListView, TemplateView, View, UpdateView, CreateView
from django.contrib.auth.views import LoginView
from django.contrib.auth.models import User
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.urls import reverse_lazy
from django.db import transaction
from django.core.exceptions import PermissionDenied
import json
import openpyxl
from zeep.helpers import serialize_object
from services.soap_client import SoapClient
from core.models import SoapRequestLog, UserRole, Role, RoleOperation
from core.utils import user_has_role
from .forms_custom import CustomUserCreationForm
import logging

logger = logging.getLogger(__name__)

# Human-friendly metadata for each Umucyo SOAP operation (used by the UI)
OPERATIONS = [
    {'name': 'getTenderInformation', 'title': 'Tender Information', 'kind': 'read', 'icon': 'bi-search',
     'desc': 'Look up a tender by its reference name and number.'},
    {'name': 'getContractInformation', 'title': 'Contract Information', 'kind': 'read', 'icon': 'bi-file-earmark-text',
     'desc': 'Retrieve contract details by contract and serial number.'},
    {'name': 'sendBidSecurityInformation', 'title': 'Bid Security', 'kind': 'submit', 'icon': 'bi-shield-check',
     'desc': 'Submit a bid security guarantee issued to a supplier.'},
    {'name': 'sendPerformSecurityInformation', 'title': 'Performance Security', 'kind': 'submit', 'icon': 'bi-award',
     'desc': 'Submit a performance security guarantee for a signed contract.'},
    {'name': 'sendAdvancePaymentInformation', 'title': 'Advance Payment Guarantee', 'kind': 'submit', 'icon': 'bi-cash-stack',
     'desc': 'Submit an advance payment guarantee for a contract.'},
    {'name': 'sendCreditLineFacility', 'title': 'Credit Line Facility', 'kind': 'submit', 'icon': 'bi-bank',
     'desc': 'Submit a credit line facility issued for a tender.'},
]
OPERATIONS_BY_NAME = {op['name']: op for op in OPERATIONS}

SECTION_TITLES = {
    'advancePaymentInfo': ('Advance payment', 'bi-cash-stack'),
    'bidSecurityInfo': ('Bid security', 'bi-shield-check'),
    'performanceSecurityInfo': ('Performance security', 'bi-award'),
    'creditLineFacilityInfo': ('Credit line facility', 'bi-bank'),
    'issueBankInfo': ('Issuing bank', 'bi-building'),
    'procuringEnityInfo': ('Procuring entity', 'bi-bank2'),
    'supplierInfo': ('Supplier', 'bi-truck'),
    'tenderNotificationInfo': ('Tender notification', 'bi-megaphone'),
    'contractInfo': ('Contract', 'bi-file-earmark-text'),
}


def group_fields(fields):
    """Group flat FIELD_CONFIG entries into titled sections by their `prefix__` and pick input types."""
    sections, index = [], {}
    for f in fields:
        f = dict(f)
        label = f.get('label', '')
        if 'type' not in f:
            if 'YYYY-MM-DD' in label:
                f['type'] = 'date'
            elif 'email' in f['name'].lower():
                f['type'] = 'email'
        key = f['name'].split('__')[0] if '__' in f['name'] else '_general'
        if key not in index:
            title, icon = SECTION_TITLES.get(key, ('General details', 'bi-info-circle'))
            index[key] = {'key': key, 'title': title, 'icon': icon, 'fields': []}
            sections.append(index[key])
        index[key]['fields'].append(f)
    return sections


class CustomLoginView(LoginView):
    template_name = 'web/login.html'

class DashboardView(LoginRequiredMixin, ListView):
    model = SoapRequestLog
    template_name = 'web/dashboard.html'
    context_object_name = 'logs'
    ordering = ['-timestamp']
    paginate_by = 20

    def get_queryset(self):
        qs = super().get_queryset().select_related('user')
        # Admins and Managers see all activity; everyone else sees only their own
        if not user_has_role(self.request.user, ['Admin', 'Manager']):
            qs = qs.filter(user=self.request.user)
        return qs

    def get_context_data(self, **kwargs):
        from django.db.models import Avg, Count, Q
        context = super().get_context_data(**kwargs)
        stats = self.get_queryset().aggregate(
            total=Count('id'),
            ok=Count('id', filter=Q(status='SUCCESS')),
            avg=Avg('duration'),
        )
        stats['failed'] = stats['total'] - stats['ok']
        stats['rate'] = round(100 * stats['ok'] / stats['total'], 1) if stats['total'] else 0
        context['stats'] = stats
        context['op_titles'] = {op['name']: op['title'] for op in OPERATIONS}
        return context

class ExportReadLogsExcelView(LoginRequiredMixin, View):
    def dispatch(self, request, *args, **kwargs):
        if not user_has_role(request.user, ['Admin', 'Manager']):
             raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        # Create a workbook and select the active worksheet
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "SOAP Logs"

        # Define headers
        headers = ['ID', 'User', 'Operation', 'Status', 'Duration (s)', 'Timestamp', 'Error Message']
        ws.append(headers)

        # Fetch data
        logs = SoapRequestLog.objects.all().order_by('-timestamp')

        # Write data rows
        for log in logs:
            username = log.user.username if log.user else 'System/Unknown'
            # Remove any timezone info for Excel compatibility if needed, or convert to string
            timestamp_str = log.timestamp.strftime('%Y-%m-%d %H:%M:%S') if log.timestamp else ''
            
            row = [
                log.id,
                username,
                log.operation,
                log.status,
                log.duration,
                timestamp_str,
                log.error_message or ''
            ]
            ws.append(row)

        # Prepare response
        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = 'attachment; filename="soap_logs_report.xlsx"'
        
        wb.save(response)
        return response

class OperationListView(LoginRequiredMixin, TemplateView):
    template_name = 'web/operation_list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['operations'] = OPERATIONS
        return context

class OperationExecuteView(LoginRequiredMixin, View):
    template_name = 'web/operation_form.html'
    
    def dispatch(self, request, *args, **kwargs):
        if not user_has_role(request.user, ['Admin', 'Underwriter']):
             raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)
    
    # Metadata for fields. In a real app, this could be introspected or config-driven.
    FIELD_CONFIG = {
        'getTenderInformation': [
            {'name': 'ref_name', 'label': 'Tender Ref Name', 'required': True},
            {'name': 'ref_number', 'label': 'Tender Ref Number', 'required': True},
        ],
        'getContractInformation': [
             {'name': 'contract_number', 'label': 'Contract Number', 'required': True},
             {'name': 'contract_serial_number', 'label': 'Contract Serial Number', 'required': True},
        ],
        'sendAdvancePaymentInformation': [
            # Top Level
            {'name': 'contractName', 'label': 'Contract Name'},
            {'name': 'contractNumber', 'label': 'Contract Number'},
            {'name': 'contractSerialNumber', 'label': 'Contract Serial Number'},
            {'name': 'contractDate', 'label': 'Contract Date (YYYY-MM-DD)'},
            # AdvancePaymentInfo
            {'name': 'advancePaymentInfo__accountNumber', 'label': 'Account Number'},
            {'name': 'advancePaymentInfo__address', 'label': 'Address'},
            {'name': 'advancePaymentInfo__amount', 'label': 'Amount'},
            {'name': 'advancePaymentInfo__amountCharacter', 'label': 'Amount (Words)'},
            {'name': 'advancePaymentInfo__expireDate', 'label': 'Expire Date (YYYY-MM-DD)'},
            {'name': 'advancePaymentInfo__guaranteeNumber', 'label': 'Guarantee Number'},
            {'name': 'advancePaymentInfo__issueDate', 'label': 'Issue Date (YYYY-MM-DD)'},
            {'name': 'advancePaymentInfo__name', 'label': 'Beneficiary Name'},
            {'name': 'advancePaymentInfo__position', 'label': 'Position'},
            {'name': 'advancePaymentInfo__startDate', 'label': 'Start Date (YYYY-MM-DD)'},
            {'name': 'advancePaymentInfo__status', 'label': 'Status'},
            {'name': 'advancePaymentInfo__unit', 'label': 'Currency Unit'},
            # IssueBankInfo
            {'name': 'issueBankInfo__bankName', 'label': 'Bank Name'},
            {'name': 'issueBankInfo__bankBranchName', 'label': 'Bank Branch Name'},
            {'name': 'issueBankInfo__bankTINNumber', 'label': 'Bank TIN'},
            {'name': 'issueBankInfo__branchAddress', 'label': 'Branch Address'},
            {'name': 'issueBankInfo__branchManagerName', 'label': 'Branch Manager Name'},
            {'name': 'issueBankInfo__securityRepresentiveName', 'label': 'Security Rep Name'},
            {'name': 'issueBankInfo__telNumber', 'label': 'Tel Number'},
            {'name': 'issueBankInfo__faxNumber', 'label': 'Update Fax Number'},
            {'name': 'issueBankInfo__email', 'label': 'Email'},
            {'name': 'issueBankInfo__comment', 'label': 'Comment'},
            # ProcuringEntityInfo
            {'name': 'procuringEnityInfo__pEName', 'label': 'PE Name'},
            {'name': 'procuringEnityInfo__pETINNumber', 'label': 'PE TIN'},
            {'name': 'procuringEnityInfo__addressPE', 'label': 'PE Address'},
            {'name': 'procuringEnityInfo__chargerNameInPE', 'label': 'PE Charger Name'},
            # SupplierInfo
            {'name': 'supplierInfo__supplierName', 'label': 'Supplier Name'},
            {'name': 'supplierInfo__supplierTINNumber', 'label': 'Supplier TIN'},
            {'name': 'supplierInfo__addressSupplier', 'label': 'Supplier Address'},
            {'name': 'supplierInfo__supplierRepresentiveName', 'label': 'Supplier Rep Name'},
        ],
        'sendBidSecurityInformation': [
            # BidSecurityInfo
            {'name': 'bidSecurityInfo__amount', 'label': 'Amount'},
            {'name': 'bidSecurityInfo__amountCharacter', 'label': 'Amount (Words)'},
            {'name': 'bidSecurityInfo__expireDate', 'label': 'Expire Date (YYYY-MM-DD)'},
            {'name': 'bidSecurityInfo__securityName', 'label': 'Security Name'},
            {'name': 'bidSecurityInfo__securityNumber', 'label': 'Security Number'},
            {'name': 'bidSecurityInfo__startDate', 'label': 'Start Date (YYYY-MM-DD)'},
            {'name': 'bidSecurityInfo__status', 'label': 'Status'},
            {'name': 'bidSecurityInfo__unit', 'label': 'Currency Unit'},
             # IssueBankInfo (Reused fields usually, but defined explicitly per op for clarity)
            {'name': 'issueBankInfo__bankName', 'label': 'Bank Name'},
            {'name': 'issueBankInfo__bankBranchName', 'label': 'Bank Branch Name'},
            {'name': 'issueBankInfo__bankTINNumber', 'label': 'Bank TIN'},
            {'name': 'issueBankInfo__branchAddress', 'label': 'Branch Address'},
            {'name': 'issueBankInfo__branchManagerName', 'label': 'Branch Manager Name'},
            {'name': 'issueBankInfo__securityRepresentiveName', 'label': 'Security Rep Name'},
            {'name': 'issueBankInfo__telNumber', 'label': 'Tel Number'},
            {'name': 'issueBankInfo__faxNumber', 'label': 'Fax Number'},
            {'name': 'issueBankInfo__email', 'label': 'Email'},
            {'name': 'issueBankInfo__comment', 'label': 'Comment'},
            # SupplierInfo
            {'name': 'supplierInfo__supplierName', 'label': 'Supplier Name'},
            {'name': 'supplierInfo__supplierTINNumber', 'label': 'Supplier TIN'},
            {'name': 'supplierInfo__addressSupplier', 'label': 'Supplier Address'},
            {'name': 'supplierInfo__supplierRepresentiveName', 'label': 'Supplier Rep Name'},
            # TenderNotificationInfo
            {'name': 'tenderNotificationInfo__tenderRefName', 'label': 'Tender Ref Name'},
            {'name': 'tenderNotificationInfo__tenderRefNumber', 'label': 'Tender Ref Number'},
            {'name': 'tenderNotificationInfo__tenderLotName', 'label': 'Tender Lot Name'},
            {'name': 'tenderNotificationInfo__tenderLotNumber', 'label': 'Tender Lot Number'},
        ],
        'sendCreditLineFacility': [
             # Top Level
            {'name': 'tenderRefName', 'label': 'Tender Ref Name'},
            {'name': 'tenderRefNumber', 'label': 'Tender Ref Number'},
            # CreditLineFacilityInfo
            {'name': 'creditLineFacilityInfo__accountNumber', 'label': 'Account Number'},
            {'name': 'creditLineFacilityInfo__amount', 'label': 'Amount'},
            {'name': 'creditLineFacilityInfo__amountCharacter', 'label': 'Amount (Words)'},
            {'name': 'creditLineFacilityInfo__creditLineNumber', 'label': 'Credit Line Number'},
            {'name': 'creditLineFacilityInfo__fromDate', 'label': 'From Date (YYYY-MM-DD)'},
            {'name': 'creditLineFacilityInfo__toDate', 'label': 'To Date (YYYY-MM-DD)'},
            {'name': 'creditLineFacilityInfo__unit', 'label': 'Currency Unit'},
             # IssueBankInfo
            {'name': 'issueBankInfo__bankName', 'label': 'Bank Name'},
            {'name': 'issueBankInfo__bankBranchName', 'label': 'Bank Branch Name'},
            {'name': 'issueBankInfo__bankTINNumber', 'label': 'Bank TIN'},
            {'name': 'issueBankInfo__branchAddress', 'label': 'Branch Address'},
            {'name': 'issueBankInfo__branchManagerName', 'label': 'Branch Manager Name'},
            {'name': 'issueBankInfo__securityRepresentiveName', 'label': 'Security Rep Name'},
            {'name': 'issueBankInfo__telNumber', 'label': 'Tel Number'},
            {'name': 'issueBankInfo__faxNumber', 'label': 'Fax Number'},
            {'name': 'issueBankInfo__email', 'label': 'Email'},
            {'name': 'issueBankInfo__comment', 'label': 'Comment'},
             # SupplierInfo
            {'name': 'supplierInfo__supplierName', 'label': 'Supplier Name'},
            {'name': 'supplierInfo__supplierTINNumber', 'label': 'Supplier TIN'},
            {'name': 'supplierInfo__addressSupplier', 'label': 'Supplier Address'},
            {'name': 'supplierInfo__supplierRepresentiveName', 'label': 'Supplier Rep Name'},
        ],
        'sendPerformSecurityInformation': [
            # PerformanceSecurityInfo
            {'name': 'performanceSecurityInfo__amount', 'label': 'Amount'},
            {'name': 'performanceSecurityInfo__amountCharacter', 'label': 'Amount (Words)'},
            {'name': 'performanceSecurityInfo__expireDate', 'label': 'Expire Date (YYYY-MM-DD)'},
            {'name': 'performanceSecurityInfo__securityName', 'label': 'Security Name'},
            {'name': 'performanceSecurityInfo__securityNumber', 'label': 'Security Number'},
            {'name': 'performanceSecurityInfo__startDate', 'label': 'Start Date (YYYY-MM-DD)'},
            {'name': 'performanceSecurityInfo__status', 'label': 'Status'},
            {'name': 'performanceSecurityInfo__unit', 'label': 'Currency Unit'},
             # IssueBankInfo
            {'name': 'issueBankInfo__bankName', 'label': 'Bank Name'},
            {'name': 'issueBankInfo__bankBranchName', 'label': 'Bank Branch Name'},
            {'name': 'issueBankInfo__bankTINNumber', 'label': 'Bank TIN'},
            {'name': 'issueBankInfo__branchAddress', 'label': 'Branch Address'},
            {'name': 'issueBankInfo__branchManagerName', 'label': 'Branch Manager Name'},
            {'name': 'issueBankInfo__securityRepresentiveName', 'label': 'Security Rep Name'},
            {'name': 'issueBankInfo__telNumber', 'label': 'Tel Number'},
            {'name': 'issueBankInfo__faxNumber', 'label': 'Fax Number'},
            {'name': 'issueBankInfo__email', 'label': 'Email'},
            {'name': 'issueBankInfo__comment', 'label': 'Comment'},
             # ContractInfo
            {'name': 'contractInfo__contractName', 'label': 'Contract Name'},
            {'name': 'contractInfo__contractNumber', 'label': 'Contract Number'},
            {'name': 'contractInfo__contractSerialNumber', 'label': 'Contract Serial Number'},
            {'name': 'contractInfo__contractDate', 'label': 'Contract Date (YYYY-MM-DD)'},
            {'name': 'contractInfo__address', 'label': 'Contract Address'},
            {'name': 'contractInfo__cellPhoneNumber', 'label': 'Contract Cell Phone'},
            {'name': 'contractInfo__eMailAddress', 'label': 'Contract Email'},
            {'name': 'contractInfo__pEName', 'label': 'Contract PE Name'},
            {'name': 'contractInfo__pETINNumber', 'label': 'Contract PE TIN'},
            {'name': 'contractInfo__supplierName', 'label': 'Contract Supplier Name'},
            {'name': 'contractInfo__supplierTINNumber', 'label': 'Contract Supplier TIN'},
            {'name': 'contractInfo__tenderRefName', 'label': 'Contract Tender Ref Name'},
            {'name': 'contractInfo__tenderRefNumber', 'label': 'Contract Tender Ref Number'},
            # Simplified LotInfo for ContractInfo - supporting one lot for MVP
            {'name': 'contractInfo__lotInfo__lotName', 'label': 'Lot Name'},
            {'name': 'contractInfo__lotInfo__lotNumber', 'label': 'Lot Number'},
        ]
    }

    def get(self, request, operation):
        fields = self.FIELD_CONFIG.get(operation, [
            {'name': 'payload_json', 'label': 'Payload (JSON)', 'type': 'textarea', 'required': True}
        ])
        return render(request, self.template_name, {
            'operation': operation,
            'op': OPERATIONS_BY_NAME.get(operation, {'name': operation, 'title': operation, 'icon': 'bi-gear'}),
            'sections': group_fields(fields),
            'field_count': len(fields),
        })

    def reconstruct_complex_objects(self, data, operation_config):
        """
        Reconstructs nested dictionaries from flat data based on FIELD_CONFIG naming convention (key__subkey).
        Handles basic nesting and simple list wrapping if keys imply index-like behavior (not yet implemented fully, using dict nesting).
        """
        result = {}
        # We explicitly process only fields defined in configuration to avoid polluting the payload with auth fields or others
        allowed_fields = [f['name'] for f in operation_config]
        
        for field in allowed_fields:
            value = data.get(field)
            # Filter out empty values to avoid sending empty strings for optional fields? 
            # WSDL usually prefers missing element or nillable. Zeep handles None as nillable if schema says so.
            # But empty string "" might be valid. Let's send what user typed if it's there.
            if value is None: 
                continue

            if '__' in field:
                parts = field.split('__')
                current = result
                for i, part in enumerate(parts[:-1]):
                    if part not in current:
                        current[part] = {}
                    current = current[part]
                current[parts[-1]] = value
            else:
                result[field] = value
        
        # Special handling: if we have lotInfo as a dict, but WSDL expects list, we might need to wrap it.
        # But 'zeep' usually auto-wraps dicts into lists if the element is maxOccurs > 1.
        # However, for nested matching, let's verify.
        # For this MVP, we rely on Zeep's dictionary mapping.
        
        return result

    def post(self, request, operation):
        # 1. Prepare Arguments
        # Umucyo credentials come from the environment, never from source code
        if not settings.UMUCYO_SOAP_ID or not settings.UMUCYO_SOAP_PASSWORD:
            logger.error("UMUCYO_SOAP_ID / UMUCYO_SOAP_PASSWORD are not configured")
            return self.render_result(error="SOAP credentials are not configured. Contact an administrator.")
        kwargs = {
            'id_val': settings.UMUCYO_SOAP_ID,
            'password': settings.UMUCYO_SOAP_PASSWORD,
        }
        
        # 2. Map Operation Name to Python Method
        method_map = {
            'getTenderInformation': 'get_tender_information',
            'sendAdvancePaymentInformation': 'send_advance_payment_information',
            'sendBidSecurityInformation': 'send_bid_security_information',
            'getContractInformation': 'get_contract_information',
            'sendCreditLineFacility': 'send_credit_line_facility',
            'sendPerformSecurityInformation': 'send_perform_security_information',
        }
        
        method_name = method_map.get(operation)
        if not method_name:
             return self.render_result(error=f"Unknown operation: {operation}")

        # 3. Extract Fields and Reconstruct Objects
        op_config = self.FIELD_CONFIG.get(operation, [])
        
        # We need to pass arguments expected by the SOAP method.
        # Reconstruct the complex object (the payload dict)
        # Note: Some methods take flattened args (getTenderInfo) and others take a dict (sendAdvance...).
        # We need to adapt.
        
        reconstructed_data = self.reconstruct_complex_objects(request.POST, op_config)
        
        try:
            if operation == 'getTenderInformation':
                # This one takes specific args in client method
                kwargs['ref_name'] = reconstructed_data.get('ref_name')
                kwargs['ref_number'] = reconstructed_data.get('ref_number')
            
            elif operation == 'getContractInformation':
                 kwargs['contract_number'] = reconstructed_data.get('contract_number')
                 kwargs['serial_number'] = reconstructed_data.get('contract_serial_number')

            elif operation == 'sendAdvancePaymentInformation':
                # Method expects payment_info dict
                # The reconstruct_complex_objects gave us a flat-ish dict structure but we need to ensure top-level args vs nested
                # our reconstructor made: {'contractName': ..., 'advancePaymentInfo': {...}}
                # The 'send_advance_payment_information' method signature in soap_client.py is:
                # def send_advance_payment_information(self, id_val, password, payment_info, user=None)
                # where payment_info is the AdvancePaymentInfoRequest dict.
                # So we pass the entire reconstructed data as 'payment_info'.
                kwargs['payment_info'] = reconstructed_data

            elif operation == 'sendBidSecurityInformation':
                kwargs['bid_info'] = reconstructed_data

            elif operation == 'sendCreditLineFacility':
                kwargs['credit_info'] = reconstructed_data
                
            elif operation == 'sendPerformSecurityInformation':
                kwargs['perform_info'] = reconstructed_data

            # 4. Execute
            client = SoapClient()
            method = getattr(client, method_name)
            result_obj = method(user=request.user, **kwargs)
            
            # Serialize
            result_json = json.dumps(serialize_object(result_obj), indent=2, default=str)
            # The client signals permission/transport failures with {"success": False, ...}
            if isinstance(result_obj, dict) and result_obj.get('success') is False:
                return self.render_result(
                    result=result_json,
                    error=result_obj.get('user_message') or result_obj.get('error') or 'Operation failed.',
                )
            return self.render_result(result=result_json)

        except Exception as e:
            return self.render_result(error=str(e))

    def render_result(self, result=None, error=None):
        from django.utils import timezone
        return render(self.request, 'web/partials/operation_result.html', {
            'result': result,
            'error': error,
            'ran_at': timezone.now(),
        })

class UserListView(LoginRequiredMixin, ListView):
    model = User
    template_name = 'web/user_list.html'
    context_object_name = 'users'
    ordering = ['username']

    def get_queryset(self):
        # Only superusers should see this page typically, or check permissions
        # Only admins should see this page
        if not user_has_role(self.request.user, ['Admin']):
            return User.objects.none()
        return super().get_queryset().prefetch_related('user_roles__role')

class UserUpdateView(LoginRequiredMixin, UpdateView):
    model = User
    # Don't expose the edited user as `user`: that would shadow the signed-in user in templates
    context_object_name = 'target_user'
    fields = ['email', 'is_active', 'is_staff']
    template_name = 'web/user_form.html'
    success_url = reverse_lazy('user_list')
    
    def dispatch(self, request, *args, **kwargs):
        if not user_has_role(request.user, ['Admin']):
             raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)
    
    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.fields['email'].required = True
        return form

    def form_valid(self, form):
        # Save user fields and roles together so a failure can't leave a user without roles
        try:
            with transaction.atomic():
                response = super().form_valid(form)
                # Clear existing roles
                UserRole.objects.filter(user=self.object).delete()
                
                role_ids = self.request.POST.getlist('roles')
                logger.info(f"Updating roles for user {self.object.username}. Raw role IDs: {role_ids}")
                
                if not role_ids:
                    logger.warning(f"No roles provided for user {self.object.username}")

                for rid in set(role_ids):
                    if rid and str(rid).isdigit():
                        UserRole.objects.create(user=self.object, role_id=int(rid))
                        logger.info(f"Assigned role ID {rid} to user {self.object.username}")
                return response
        except Exception as e:
            logger.error(f"Error updating user {self.object.username}: {e}", exc_info=True)
            messages.error(self.request, f"Error updating user: {e}")
            return self.form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['all_roles'] = Role.objects.all()
        # Ensure we're only getting role IDs
        roles = UserRole.objects.filter(user=self.object).select_related('role')
        context['user_role_ids'] = [ur.role.id for ur in roles]
        return context

class UserCreateView(LoginRequiredMixin, CreateView):
    model = User
    form_class = CustomUserCreationForm
    template_name = 'web/user_create.html'
    success_url = reverse_lazy('user_list')

    def dispatch(self, request, *args, **kwargs):
        if not user_has_role(request.user, ['Admin']):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['all_roles'] = Role.objects.all()
        return context

    def form_valid(self, form):
        try:
            with transaction.atomic():
                response = super().form_valid(form)
                # Create roles
                role_ids = self.request.POST.getlist('roles')
                logger.info(f"Creating roles for new user {self.object.username}. Raw role IDs: {role_ids}")
                
                for rid in set(role_ids):
                    if rid and str(rid).isdigit():
                        UserRole.objects.create(user=self.object, role_id=int(rid))
                        logger.info(f"Assigned role ID {rid} to new user {self.object.username}")
                return response
        except Exception as e:
            logger.error(f"Error creating user and assigning roles: {e}", exc_info=True)
            messages.error(self.request, f"Error creating user: {e}")
            return self.form_invalid(form)


class UserToggleActiveView(LoginRequiredMixin, View):
    def post(self, request, pk):
        if not user_has_role(request.user, ['Admin']):
            raise PermissionDenied
        
        try:
            user = User.objects.get(pk=pk)
            # Prevent deactivating yourself? Optional safeguard
            if user == request.user:
                messages.error(request, "You cannot deactivate yourself.")
            else:
                user.is_active = not user.is_active
                user.save()
                status = "activated" if user.is_active else "deactivated"
                messages.success(request, f"User {user.username} has been {status}.")
                logger.info(f"User {user.username} (ID: {user.id}) was {status} by Admin {request.user.username}")
        except User.DoesNotExist:
            messages.error(request, "User not found.")
        except Exception as e:
            logger.error(f"Error toggling user active status: {e}", exc_info=True)
            messages.error(request, f"An error occurred: {e}")
            
        return redirect('user_list')
