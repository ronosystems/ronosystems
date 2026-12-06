from django.db.models.signals import post_save
from django.dispatch import receiver
from django.conf import settings
from .models import Member

@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def sync_member_details(sender, instance, **kwargs):
    """
    When a global User is saved, update their linked Chama Member profile 
    with the new email, phone, and name.
    """
    # We only want to sync if the user is already linked to a Chama member
    try:
        member = Member.objects.get(user=instance)
        
        updated = False
        if member.email != instance.email:
            member.email = instance.email
            updated = True
            
        if member.phone != instance.phone:
            member.phone = instance.phone
            updated = True
            
        new_full_name = f"{instance.first_name} {instance.last_name}".strip()
        if new_full_name and member.full_name != new_full_name:
            member.full_name = new_full_name
            updated = True
            
        if updated:
            # Use update_fields to avoid triggering other signals recursively
            member.save(update_fields=['email', 'phone', 'full_name'])
            
    except Member.DoesNotExist:
        pass # This user is not a chama member, so nothing to sync